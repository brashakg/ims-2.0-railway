"""What an edit owes the shelf and the books, however its request ends.

Codex round 4 of PR #1393, 7 November 2026. Each test below failed on the reviewed
head a57a07c9 for the reported reason (real repositories over mongomock; the same
cases were run over real HTTP on real Mongo, see the handover). Every outcome is
read back off the collections, never the reply. No emoji (Windows cp1252).

  1  a landed edit whose settle never ran was finished by nothing
  2  a claim that wrote and lost its reply on a saved bill stranded the unit
  3  a payment during an edit left a paid bill showing money due
  4  a correction erased frozen cost and, on an id-only line, SKU / category / HSN
  5  a raised lens quantity outlived its bill; positional commits misread new lines
  6  the edit doors skipped the spectacle-prescription gate
  7  till and add-item stored a stock_id on a line that took no unit
  8  a piece taken off a bill that left had no return path; a failed give-back
     of an unsaved edit lived only in a log
  R  an identical revised-invoice retry spent a second serial (owner ruling 11-07)
"""
from __future__ import annotations

import asyncio
import os
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta
from api.utils.event_time import utc_now_naive

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("JWT_SECRET_KEY", "test-secret-key-for-unit-tests")
os.environ.setdefault("MONGODB_URI", "")

pytest.importorskip("mongomock")

from tests.test_order_edit_stock_identity import (  # noqa: E402,F401  (fixtures)
    ADMIN,
    DOORS,
    FR,
    SVC,
    STAFF,
    STORE,
    _as_sent,
    _cancel,
    _edit,
    _lens,
    _lens_bill,
    _lens_line,
    _lens_sent,
    _line,
    _no_flag_left,
    _order,
    _other_line,
    _saved_bill,
    _sell,
    _order_id,
    _sold_to,
    _token,
    _unit,
    cells,
    door,
    invoiced,
    shop,
)

FLAG = "line_remove_stock_release_failed"


def _ops(shop, oid):
    return list(shop["db"].get_collection("order_edit_ops").find({"order_id": oid}, {"_id": 0}))


def _op_states(shop, oid):
    return [op["state"] for op in _ops(shop, oid)]


def _sweep(shop):
    """Run the scheduler's tick with every row past an in-flight press's lifetime."""
    from api.routers.orders import edit_ops

    shop["db"].get_collection("order_edit_ops").update_many(
        {}, {"$set": {"created_at": utc_now_naive() - timedelta(hours=1), "lease_until": None}}
    )
    return asyncio.run(edit_ops.sweep_edit_ops())


@pytest.fixture
def tasks(shop, monkeypatch):
    from api import dependencies as dm
    from database.repositories.task_repository import TaskRepository

    repo = TaskRepository(shop["db"].get_collection("tasks"))
    monkeypatch.setattr(dm, "get_task_repository", lambda: repo)
    return shop["db"].get_collection("tasks")


def _press_unreadable(client, monkeypatch, door, oid, lines):
    """The save lands, its reply is lost and the bill cannot be read back."""
    from database.repositories.order_repository import OrderRepository

    real_write, real_read = OrderRepository.update_if, OrderRepository.find_by_id
    fired = []

    def landed_then_dark(self, key, expected, data, *a, **k):
        answer = real_write(self, key, expected, data, *a, **k)
        if "items" in data and not fired:
            fired.append(True)
            raise TimeoutError("reply lost and the database gone")
        return answer

    def dark(self, key, *a, **k):
        return None if fired else real_read(self, key, *a, **k)

    quiet = type(client)(client.app, raise_server_exceptions=False)
    with monkeypatch.context() as m:
        m.setattr(OrderRepository, "update_if", landed_then_dark)
        m.setattr(OrderRepository, "find_by_id", dark)
        r = quiet.put(
            f"/api/v1/orders/{oid}/{door.name}",
            json={"reason": "correcting this bill", "items": lines, **DOORS[door.name]},
            headers=_token(ADMIN),
        )
    assert fired and r.status_code >= 500, r.text


def _unreadable_bill(client, shop, door, monkeypatch):
    """A bill whose landed edit dropped a frame and could not settle it."""
    oid = door.arm(_saved_bill(client, shop, [_line(FR, stock_id="SU-FR-A"), _line(SVC)]))
    keep = next(ln for ln in _order(shop, oid)["items"] if ln["product_id"] == SVC)
    lines = [_as_sent(keep)]
    _press_unreadable(client, monkeypatch, door, oid, lines)
    assert len(_order(shop, oid)["items"]) == 1
    assert _unit(shop, "SU-FR-A")["status"] == "SOLD", "never freed on a guess"
    assert _order(shop, oid)[FLAG] is True
    assert _op_states(shop, oid) == ["OPEN"]
    return oid, lines


# ---------------------------------------------------------------------------
# 1 -- a landed edit that could not settle is finished, not flagged and forgotten
# ---------------------------------------------------------------------------


def test_an_identical_retry_finishes_the_settle(client, shop, door, monkeypatch):
    oid, lines = _unreadable_bill(client, shop, door, monkeypatch)
    r = door.press(oid, lines)
    assert r.status_code == 200, r.text
    unit = _unit(shop, "SU-FR-A")
    assert (unit["status"], unit.get("order_id")) == ("AVAILABLE", None)
    _no_flag_left(shop, oid)
    assert "SETTLED" in _op_states(shop, oid) and "OPEN" not in _op_states(shop, oid)


def test_the_sweep_finishes_a_settle_nobody_retried(client, shop, door, monkeypatch):
    oid, _lines = _unreadable_bill(client, shop, door, monkeypatch)
    assert _sweep(shop)["settled"] == 1
    assert _unit(shop, "SU-FR-A")["status"] == "AVAILABLE"
    _no_flag_left(shop, oid)
    assert _sweep(shop) == {"settled": 0, "given_back": 0, "unfinished": 0, "tasks": 0}


def test_a_settle_that_died_halfway_resumes_by_name(client, shop, door, monkeypatch):
    """A first-available unit has no name on the bill, so a blind re-run would
    free the unit the bill still sells. The op named it before the save."""
    from database.repositories.product_repository import StockRepository

    shop["db"].get_collection("stock_units").insert_one(
        {"stock_id": "SU-FR-C", "barcode": "BC-C", "product_id": FR, "store_id": STORE,
         "status": "AVAILABLE", "quantity": 1}
    )
    oid = door.arm(_saved_bill(client, shop, [_line(FR, quantity=3), _line(SVC)]))
    assert len(_sold_to(shop, oid)) == 3
    frame = next(ln for ln in _order(shop, oid)["items"] if ln["product_id"] == FR)
    other = next(ln for ln in _order(shop, oid)["items"] if ln["product_id"] == SVC)

    def dead(self, *a, **k):
        raise TimeoutError("stock store gone")

    with monkeypatch.context() as m:
        m.setattr(StockRepository, "release_sold_units_for_order", dead)
        r = door.press(oid, [_as_sent(frame, quantity=2), _as_sent(other)])
    assert r.status_code == 200, r.text
    assert len(_sold_to(shop, oid)) == 3 and _order(shop, oid)[FLAG] is True
    assert _op_states(shop, oid) == ["OPEN"]
    assert _sweep(shop)["settled"] == 1
    assert len(_sold_to(shop, oid)) == 2, "one piece back, and only one"
    assert _sweep(shop)["settled"] == 0
    assert len(_sold_to(shop, oid)) == 2
    _no_flag_left(shop, oid)


def test_a_retried_settle_gives_a_lowered_lens_back_once(client, shop, cells, door, monkeypatch):
    oid, stored = _lens_bill(client, shop, cells, qty=3)
    door.arm(oid)
    lines = [_other_line(shop, oid), _lens_sent(stored, quantity=1)]
    _press_unreadable(client, monkeypatch, door, oid, lines)
    assert cells.read() == (5, 3)
    assert door.press(oid, lines).status_code == 200
    assert cells.read() == (5, 1)
    assert door.press(oid, lines).status_code == 200
    assert cells.read() == (5, 1)
    _no_flag_left(shop, oid)


def test_an_edit_that_never_landed_is_not_settled(client, shop, door, monkeypatch):
    """Its id is not on the bill, so the dropped line's unit stays with the bill."""
    from database.repositories.order_repository import OrderRepository

    oid = door.arm(_saved_bill(client, shop, [_line(FR, stock_id="SU-FR-A"), _line(SVC)]))
    keep = next(ln for ln in _order(shop, oid)["items"] if ln["product_id"] == SVC)
    with monkeypatch.context() as m:
        m.setattr(OrderRepository, "update_if", lambda *a, **k: False)
        assert door.press(oid, [_as_sent(keep)]).status_code == 409
    assert _sold_to(shop, oid) == ["SU-FR-A"]
    assert len(_order(shop, oid)["items"]) == 2
    assert _op_states(shop, oid) == ["GIVEN_BACK"]
    _no_flag_left(shop, oid)


def test_what_cannot_finish_reaches_the_tasks_board(client, shop, door, tasks, monkeypatch):
    from database.repositories.product_repository import StockRepository

    oid, _lines = _unreadable_bill(client, shop, door, monkeypatch)

    def dead(self, *a, **k):
        raise TimeoutError("stock store gone")

    with monkeypatch.context() as m:
        m.setattr(StockRepository, "release_sold_units_for_order", dead)
        assert _sweep(shop)["tasks"] == 1
        assert _sweep(shop)["tasks"] == 1  # the same task, not a second
    rows = list(tasks.find({"source_ref": f"order_stock_unsettled:{oid}"}))
    assert len(rows) == 1 and rows[0]["status"] == "OPEN" and rows[0]["store_id"] == STORE
    assert _order(shop, oid)["order_number"] in rows[0]["title"]
    assert _sweep(shop)["settled"] == 1
    _no_flag_left(shop, oid)
    assert tasks.find_one({"source_ref": f"order_stock_unsettled:{oid}"})["status"] == "COMPLETED"


def test_the_remove_item_doors_flag_is_read_too(client, shop, tasks):
    """The flag nothing read: any bill carrying it reaches the board."""
    oid = _saved_bill(client, shop, [_line(FR, stock_id="SU-FR-A")], status="DRAFT")
    shop["db"].get_collection("orders").update_one(
        {"order_id": oid}, {"$set": {FLAG: True, "line_remove_stock_failed_item_id": "L-1"}}
    )
    assert _sweep(shop)["tasks"] == 1
    assert "L-1" in tasks.find_one({"source_ref": f"order_stock_unsettled:{oid}"})["description"]


# ---------------------------------------------------------------------------
# 2 -- a claim that cannot be given back at once ends in the sweep
# ---------------------------------------------------------------------------


def test_a_lost_claim_that_will_not_go_back_is_swept(client, shop, door, monkeypatch):
    from database.repositories.product_repository import StockRepository

    oid = door.arm(_saved_bill(client, shop, [_line(SVC)]))
    keep = _as_sent(_order(shop, oid)["items"][0])
    real = StockRepository.mark_sold

    def wrote_then_lost(self, *a, **k):
        real(self, *a, **k)
        return False

    def dead(self, *a, **k):
        raise TimeoutError("stock store gone")

    with monkeypatch.context() as m:
        m.setattr(StockRepository, "mark_sold", wrote_then_lost)
        m.setattr(StockRepository, "release_sold_units_for_order", dead)
        assert door.press(oid, [keep, _line(FR, stock_id="SU-FR-A")]).status_code == 409
    assert _unit(shop, "SU-FR-A")["status"] == "SOLD"
    assert _op_states(shop, oid) == ["OPEN"]
    assert _sweep(shop)["given_back"] == 1
    assert _unit(shop, "SU-FR-A")["status"] == "AVAILABLE"
    r = door.press(oid, [keep, _line(FR, stock_id="SU-FR-A")])
    assert r.status_code == 200, r.text
    assert _sold_to(shop, oid) == ["SU-FR-A"]


def test_a_refused_press_never_frees_another_presses_claim(client, shop, door, monkeypatch):
    """Two presses, one bill: the loser's refusal must not free the winner's unit
    while the winner's save is still on its way."""
    from database.repositories.product_repository import StockRepository

    oid = door.arm(_saved_bill(client, shop, [_line(SVC)]))
    keep = _as_sent(_order(shop, oid)["items"][0])
    repo = StockRepository(shop["db"].get_collection("stock_units"))
    assert repo.mark_sold("SU-FR-A", oid, STORE, [FR], claim_op="the-other-press")
    r = door.press(oid, [keep, _line(FR, stock_id="SU-FR-A")])
    assert r.status_code == 409, r.text
    assert _unit(shop, "SU-FR-A")["status"] == "SOLD"
    assert _unit(shop, "SU-FR-A")["order_id"] == oid


def test_add_item_gives_back_a_lost_claim_too(client, shop, monkeypatch):
    from database.repositories.product_repository import StockRepository

    oid = _saved_bill(client, shop, [_line(SVC)], status="DRAFT")
    real = StockRepository.mark_sold

    def wrote_then_lost(self, *a, **k):
        real(self, *a, **k)
        return False

    with monkeypatch.context() as m:
        m.setattr(StockRepository, "mark_sold", wrote_then_lost)
        r = client.post(f"/api/v1/orders/{oid}/items", json=_line(FR, stock_id="SU-FR-A"),
                        headers=_token(STAFF))
    assert r.status_code == 409, r.text
    assert _unit(shop, "SU-FR-A")["status"] == "AVAILABLE"
    r = client.post(f"/api/v1/orders/{oid}/items", json=_line(FR, stock_id="SU-FR-A"),
                    headers=_token(STAFF))
    assert r.status_code == 200, r.text
    assert _sold_to(shop, oid) == ["SU-FR-A"]


# ---------------------------------------------------------------------------
# 3 -- a payment during an edit
# ---------------------------------------------------------------------------


def _pay_during_the_save(shop, monkeypatch, oid, amount):
    from database.repositories.order_repository import OrderRepository

    real = OrderRepository.update_if
    fired = []

    def paid_first(self, key, expected, data, *a, **k):
        if key == oid and "items" in data and not fired:
            fired.append(True)
            shop["db"].get_collection("orders").update_one(
                {"order_id": oid},
                {"$push": {"payments": {"method": "CASH", "amount": amount}},
                 "$inc": {"amount_paid": amount}},
            )
        return real(self, key, expected, data, *a, **k)

    monkeypatch.setattr(OrderRepository, "update_if", paid_first)
    return fired


def test_a_payment_during_an_edit_stops_a_false_receivable(client, shop, door, monkeypatch):
    oid = door.arm(_saved_bill(client, shop, [_line(FR, stock_id="SU-FR-A"), _line(SVC)]))
    keep = next(ln for ln in _order(shop, oid)["items"] if ln["product_id"] == SVC)
    with monkeypatch.context() as m:
        fired = _pay_during_the_save(shop, m, oid, 200.0)
        r = door.press(oid, [_as_sent(keep)])
    assert fired and r.status_code == 409, r.text
    order = _order(shop, oid)
    assert len(order["items"]) == 2, "the edit read a different money picture: it did not land"
    assert order["amount_paid"] == 200.0
    assert _sold_to(shop, oid) == ["SU-FR-A"]
    r = door.press(oid, [_as_sent(keep)])
    assert r.status_code == 200, r.text
    order = _order(shop, oid)
    assert (order["grand_total"], order["amount_paid"], order["balance_due"]) == (200.0, 200.0, 0.0)
    assert order["payment_status"] == "PAID"
    assert _unit(shop, "SU-FR-A")["status"] == "AVAILABLE"


# ---------------------------------------------------------------------------
# 4 -- the frozen cost and the server's line fields
# ---------------------------------------------------------------------------


def test_a_price_correction_keeps_the_frozen_cost(client, shop, door):
    oid = door.arm(_saved_bill(client, shop, [_line(FR, stock_id="SU-FR-A")]))
    stored = _order(shop, oid)["items"][0]
    assert stored["cost_at_sale"] == 2000.0
    r = door.press(oid, [_as_sent(stored, unit_price=4000.0)])
    assert r.status_code == 200, r.text
    line = _order(shop, oid)["items"][0]
    assert line["cost_at_sale"] == 2000.0, "erased the frozen cost"
    assert line["stock_id"] == "SU-FR-A"


def test_the_request_cannot_set_the_frozen_cost(client, shop, door):
    oid = door.arm(_saved_bill(client, shop, [_line(FR, stock_id="SU-FR-A")]))
    stored = _order(shop, oid)["items"][0]
    assert door.press(oid, [_as_sent(stored, unit_price=4000.0, cost_at_sale=1.0)]).status_code == 200
    assert _order(shop, oid)["items"][0]["cost_at_sale"] == 2000.0


def test_an_id_only_line_keeps_sku_category_hsn_and_tax(client, shop, door):
    oid = door.arm(_saved_bill(client, shop, [_line(FR, stock_id="SU-FR-A", category="FRAME")]))
    orders = shop["db"].get_collection("orders")
    orders.update_one({"order_id": oid}, {"$set": {"items.0.hsn_code": "900311", "items.0.mrp": 5000.0}})
    stored = _order(shop, oid)["items"][0]
    r = door.press(oid, [{"item_id": stored["item_id"], "item_type": stored["item_type"],
                          "unit_price": stored["unit_price"]}])
    assert r.status_code == 200, r.text
    line = _order(shop, oid)["items"][0]
    for field in ("sku", "category", "hsn_code", "brand", "mrp", "product_name", "cost_at_sale"):
        assert line.get(field) == stored.get(field), field
    assert line["gst_rate"] == stored["gst_rate"]
    assert line["tax_amount"] == stored["tax_amount"]


def test_a_new_line_takes_its_cost_and_fields_from_the_master(client, shop, door):
    oid = door.arm(_saved_bill(client, shop, [_line(SVC)]))
    keep = _as_sent(_order(shop, oid)["items"][0])
    line = {"item_type": "FRAME", "product_id": FR, "product_name": "x", "unit_price": 5000.0,
            "stock_id": "SU-FR-A", "cost_at_sale": 1.0}
    r = door.press(oid, [keep, line])
    assert r.status_code == 200, r.text
    new = next(ln for ln in _order(shop, oid)["items"] if ln["product_id"] == FR)
    assert new["cost_at_sale"] == 2000.0, "the master's cost, never the request's"
    assert new["sku"] == "FR-CARRERA-CA1-54"
    assert new["category"] == "FRAME"
    assert new["brand"] == "Generic"


# ---------------------------------------------------------------------------
# 5 -- every reservation has one identity through its whole life
# ---------------------------------------------------------------------------


def _cut(oid, line, position=1):
    """The workshop's own hook, as its MOUNTED door calls it."""
    from api.services.lens_stock_hook import commit_for_workshop_dispatch

    return asyncio.run(commit_for_workshop_dispatch(
        order_item=line, order_id=oid, line_index=position, store_id=STORE,
        user={"user_id": "workshop", "roles": ["SUPERADMIN"], "store_ids": [STORE],
              "active_store_id": STORE},
    ))


def test_a_raised_cut_lens_cancels_back_to_the_cut_piece_only(client, shop, cells):
    oid, stored = _lens_bill(client, shop, cells)
    assert _cut(oid, stored)["status"] == "committed"
    assert cells.read() == (4, 0)
    lines = [_other_line(shop, oid), _lens_sent(stored, quantity=2)]
    assert _edit(client, oid, lines).status_code == 200
    assert cells.read() == (4, 1)
    _cancel(client, oid)
    assert cells.read() == (4, 0), "the uncut extra piece stayed held on a cancelled bill"
    client.post(f"/api/v1/orders/{oid}/cancel", params={"reason": "customer left"}, headers=_token(ADMIN))
    assert cells.read() == (4, 0), "a second cancel moves nothing"


def test_a_raise_on_a_line_with_no_reservation_still_goes_back(client, shop, cells):
    """The line's own reserve failed soft at sale: its extra piece has its own key."""
    oid, stored = _lens_bill(client, shop, cells)
    shop["db"].get_collection("lens_stock_audit").delete_many({"source_id": f"{oid}#{stored['item_id']}"})
    shop["db"].get_collection("lens_stock_lines").update_many({}, {"$set": {"reserved": 0}})
    assert _edit(client, oid, [_other_line(shop, oid), _lens_sent(stored, quantity=2)]).status_code == 200
    assert cells.read() == (5, 1)
    _cancel(client, oid)
    assert cells.read() == (5, 0)


def test_a_raised_lens_mounted_commits_every_piece_once(client, shop, cells):
    oid, stored = _lens_bill(client, shop, cells)
    assert _edit(client, oid, [_other_line(shop, oid), _lens_sent(stored, quantity=3)]).status_code == 200
    assert cells.read() == (5, 3)
    line = _lens_line(shop, oid)
    _cut(oid, line)
    assert cells.read() == (2, 0)
    _cut(oid, line)
    assert cells.read() == (2, 0)


def test_lowering_gives_back_the_uncut_extra_first(client, shop, cells):
    oid, stored = _lens_bill(client, shop, cells)
    _cut(oid, stored)
    assert _edit(client, oid, [_other_line(shop, oid), _lens_sent(stored, quantity=3)]).status_code == 200
    assert cells.read() == (4, 2)
    line = _lens_line(shop, oid)
    assert _edit(client, oid, [_other_line(shop, oid), _lens_sent(line, quantity=2)]).status_code == 200
    assert cells.read() == (4, 1)
    assert _lens_line(shop, oid)["lens_holds"][0]["qty"] == 1
    _cancel(client, oid)
    assert cells.read() == (4, 0)


def test_a_replacement_at_a_cut_position_is_its_own_lens(client, shop, cells):
    """The new line sits where the cut one sat. It is not cut: the workshop's
    commit reaches it, and a cancel before that gives it back."""
    oid, stored = _lens_bill(client, shop, cells)
    _cut(oid, stored)
    assert cells.read() == (4, 0)
    cells(sph=-2.0, on_hand=2)
    lines = [_other_line(shop, oid), _lens(power=-2.0)]
    assert _edit(client, oid, lines).status_code == 200
    assert cells.read(-2.0) == (2, 1)
    new = _lens_line(shop, oid)
    assert new["item_id"] != stored["item_id"] and new["lens_key_own"] is True
    _cancel(client, oid)
    assert cells.read(-2.0) == (2, 0)
    assert cells.read() == (4, 0), "the cut piece stays consumed"


def test_a_replacement_at_a_cut_position_commits_when_mounted(client, shop, cells):
    oid, stored = _lens_bill(client, shop, cells)
    _cut(oid, stored)
    cells(sph=-2.0, on_hand=2)
    assert _edit(client, oid, [_other_line(shop, oid), _lens(power=-2.0)]).status_code == 200
    assert _cut(oid, _lens_line(shop, oid))["status"] == "committed"
    assert cells.read(-2.0) == (1, 0)


def test_an_older_positional_commit_still_counts_for_an_older_line(client, shop, cells):
    """A line sold before this build, cut under its position: never released."""
    cells(on_hand=5)
    r = _sell(client, [_lens()], roles=ADMIN)
    assert r.status_code in (200, 201), r.text
    oid = _order_id(r)
    assert cells.read() == (5, 1)
    shop["db"].get_collection("lens_stock_audit").insert_one(
        {"source_id": f"{oid}#0#commit", "action": "commit"}
    )
    shop["db"].get_collection("lens_stock_lines").update_many({}, {"$set": {"on_hand": 4, "reserved": 0}})
    assert _cut(oid, _lens_line(shop, oid), position=0)["status"] == "already_committed"
    _cancel(client, oid)
    assert cells.read() == (4, 0)


def _shipped_bill(shop, invoiced, items):
    oid = invoiced(items)
    shop["db"].get_collection("orders").update_one({"order_id": oid}, {"$set": {"status": "SHIPPED"}})
    return oid


def _revise(client, oid, lines):
    return _edit(client, oid, lines, route="superadmin-invoice-change", mode="REVISED_INVOICE")


def test_a_lens_added_to_a_shipped_bill_is_out_at_once(client, shop, cells, invoiced):
    cells(on_hand=5)
    oid = _shipped_bill(shop, invoiced, [_line(SVC)])
    keep = _as_sent(_order(shop, oid)["items"][0])
    r = _revise(client, oid, [keep, _lens()])
    assert r.status_code == 200, r.text
    assert cells.read() == (4, 0), "a reservation nothing would ever commit"
    assert _revise(client, oid, [keep, _lens_sent(_lens_line(shop, oid))]).status_code == 200
    assert cells.read() == (4, 0)


def test_a_lost_reply_on_a_shipped_lens_still_commits_once(client, shop, cells, invoiced, monkeypatch):
    from database.repositories.order_repository import OrderRepository

    cells(on_hand=5)
    oid = _shipped_bill(shop, invoiced, [_line(SVC)])
    keep = _as_sent(_order(shop, oid)["items"][0])
    lines = [keep, _lens()]
    real = OrderRepository.update_if

    def lost(self, *a, **k):
        real(self, *a, **k)
        raise TimeoutError("reply lost")

    quiet = type(client)(client.app, raise_server_exceptions=False)
    with monkeypatch.context() as m:
        m.setattr(OrderRepository, "update_if", lost)
        r = quiet.put(f"/api/v1/orders/{oid}/superadmin-invoice-change",
                      json={"reason": "correcting this bill", "items": lines, "mode": "REVISED_INVOICE"},
                      headers=_token(ADMIN))
    assert r.status_code >= 500
    assert cells.read() == (4, 0)
    assert _revise(client, oid, lines).status_code == 200
    assert cells.read() == (4, 0)


def test_handover_commits_what_an_edit_added_past_the_workshop(client, shop, cells):
    oid, stored = _lens_bill(client, shop, cells)
    _cut(oid, stored)
    assert _edit(client, oid, [_other_line(shop, oid), _lens_sent(stored, quantity=2)]).status_code == 200
    assert cells.read() == (4, 1)
    shop["db"].get_collection("orders").update_one(
        {"order_id": oid},
        {"$set": {"status": "READY", "amount_paid": 2200.0, "balance_due": 0.0, "payment_status": "PAID"}},
    )
    r = client.post(f"/api/v1/orders/{oid}/deliver", headers=_token(ADMIN))
    assert r.status_code == 200, r.text
    assert cells.read() == (3, 0), "the extra piece left with the customer"


# ---------------------------------------------------------------------------
# 6 -- the prescription gate
# ---------------------------------------------------------------------------


def _no_rx(**over):
    line = _lens(**over)
    line.pop("prescription_id")
    return line


def test_the_same_rx_less_lens_is_refused_at_the_till_and_at_the_edit(client, shop, cells, door):
    cells(on_hand=5)
    assert _sell(client, [_no_rx()], roles=ADMIN).status_code == 422
    oid = door.arm(_saved_bill(client, shop, [_line(SVC)]))
    keep = _as_sent(_order(shop, oid)["items"][0])
    bill = _order(shop, oid)
    r = door.press(oid, [keep, _no_rx()])
    assert r.status_code == 422, r.text
    assert "prescription" in r.json()["detail"]
    assert cells.read() == (5, 0)
    assert _order(shop, oid) == bill


def test_an_rx_that_is_not_this_customers_is_refused(client, shop, cells, door):
    cells(on_hand=5)
    shop["db"].get_collection("prescriptions").insert_one(
        {"prescription_id": "RX-OTHER", "customer_id": "someone-else", "prescription_date": "2026-11-01"}
    )
    oid = door.arm(_saved_bill(client, shop, [_line(SVC)]))
    keep = _as_sent(_order(shop, oid)["items"][0])
    assert door.press(oid, [keep, _lens(prescription_id="RX-OTHER")]).status_code == 422
    assert cells.read() == (5, 0)


def test_an_admin_may_bill_on_an_expired_rx_as_at_the_till(client, shop, cells, door):
    cells(on_hand=5)
    shop["db"].get_collection("prescriptions").insert_one(
        {"prescription_id": "RX-OLD", "customer_id": "cust-psi", "prescription_date": "2019-01-01"}
    )
    oid = door.arm(_saved_bill(client, shop, [_line(SVC)]))
    keep = _as_sent(_order(shop, oid)["items"][0])
    r = door.press(oid, [keep, _lens(prescription_id="RX-OLD")])
    assert r.status_code == 200, r.text


def test_a_price_correction_of_an_old_rx_less_lens_still_saves(client, shop, cells, door):
    """Historical: the stored line predates the gate and the edit decides nothing
    clinical about it."""
    oid, stored = _lens_bill(client, shop, cells)
    door.arm(oid)
    shop["db"].get_collection("orders").update_one(
        {"order_id": oid, "items.item_id": stored["item_id"]},
        {"$set": {"items.$.prescription_id": None}},
    )
    stored = _lens_line(shop, oid)
    r = door.press(oid, [_other_line(shop, oid), _lens_sent(stored, unit_price=900.0)])
    assert r.status_code == 200, r.text


def test_a_changed_rx_on_a_stored_line_is_checked(client, shop, cells, door):
    oid, stored = _lens_bill(client, shop, cells)
    door.arm(oid)
    r = door.press(oid, [_other_line(shop, oid), _lens_sent(stored, prescription_id="RX-GHOST")])
    assert r.status_code == 422, r.text


def test_a_changed_power_keeps_its_rx_and_answers_to_the_gate(client, shop, cells):
    oid, stored = _lens_bill(client, shop, cells)
    cells(sph=-2.0, on_hand=2)
    r = _edit(client, oid, [_other_line(shop, oid), _lens_sent(stored, sph=-2.0)])
    assert r.status_code == 200, r.text
    assert _lens_line(shop, oid)["prescription_id"] == "RX-PSI-1"


# ---------------------------------------------------------------------------
# 7 -- QUIETLY STRIP (owner ruling 2026-11-07)
# ---------------------------------------------------------------------------


def test_the_till_drops_a_stock_id_from_a_service_line(client, shop):
    before = _unit(shop, "SU-FR-A")
    r = _sell(client, [_line(SVC, stock_id="SU-FR-A")])
    assert r.status_code == 201, r.text
    assert _order(shop, _order_id(r))["items"][0].get("stock_id") is None
    assert _unit(shop, "SU-FR-A") == before


def test_add_item_drops_a_stock_id_from_a_service_line(client, shop):
    oid = _saved_bill(client, shop, [_line(SVC)], status="DRAFT")
    before = _unit(shop, "SU-FR-A")
    r = client.post(f"/api/v1/orders/{oid}/items", json=_line(SVC, stock_id="SU-FR-A"),
                    headers=_token(STAFF))
    assert r.status_code == 200, r.text
    assert all(ln.get("stock_id") is None for ln in _order(shop, oid)["items"])
    assert _unit(shop, "SU-FR-A") == before


def test_a_virtual_made_to_order_line_drops_it_too(client, shop):
    r = _sell(client, [{"item_type": "FRAME", "product_id": "custom-1", "product_name": "Made to order",
                        "quantity": 1, "unit_price": 300.0, "stock_id": "SU-FR-A"}])
    assert r.status_code == 201, r.text
    assert _order(shop, _order_id(r))["items"][0].get("stock_id") is None


def test_a_scanned_lens_keeps_its_id_and_a_frame_keeps_its_unit(client, shop, cells):
    cells(on_hand=5)
    r = _sell(client, [_lens(stock_id="SCANNED-LENS"), _line(FR, stock_id="SU-FR-A")])
    assert r.status_code == 201, r.text
    lens, frame = _order(shop, _order_id(r))["items"]
    assert lens["stock_id"] == "SCANNED-LENS"
    assert frame["stock_id"] == "SU-FR-A"
    assert _unit(shop, "SU-FR-A")["status"] == "SOLD"


# ---------------------------------------------------------------------------
# 8 -- the piece that left with the parcel, and the give-back that failed
# ---------------------------------------------------------------------------


@pytest.fixture
def counter(shop, monkeypatch):
    """The real return door on this shop's repositories."""
    from api.routers import returns
    from database.repositories.order_repository import OrderRepository
    from database.repositories.product_repository import StockRepository

    db = shop["db"]
    monkeypatch.setattr(returns, "get_order_repository",
                        lambda: OrderRepository(db.get_collection("orders")))
    monkeypatch.setattr(returns, "get_stock_repository",
                        lambda: StockRepository(db.get_collection("stock_units")))

    def claim(order_id, line, qty, token=None, **_):
        """mongomock cannot run the door's positional $elemMatch-with-$or update,
        so this stands in for that one write, by the same rule. The real write
        was run on real Mongo over HTTP (the handover's return probe)."""
        orders = db.get_collection("orders")
        lines = orders.find_one({"order_id": order_id})["removed_lines"]
        at = next(i for i, ln in enumerate(lines) if ln["item_id"] == line["item_id"])
        if float(lines[at].get("returned_qty") or 0) + qty > float(lines[at]["quantity"]):
            return False
        orders.update_one({"order_id": order_id}, {"$inc": {f"removed_lines.{at}.returned_qty": qty}})
        return True

    monkeypatch.setattr(returns, "_claim_returnable_qty", claim)


def _return_piece(client, oid, item_id, qty=1, **over):
    return client.post(
        "/api/v1/returns",
        json={"order_id": oid, "return_type": "RETURN",
              "items": [{"order_item_id": item_id, "return_qty": qty, "unit_price": 0, **over}]},
        headers=_token(ADMIN),
    )


def _parcel_with_a_piece_removed(client, shop, invoiced):
    oid = _shipped_bill(shop, invoiced, [_line(FR, stock_id="SU-FR-A"), _line(SVC)])
    frame = next(ln for ln in _order(shop, oid)["items"] if ln["product_id"] == FR)
    keep = next(ln for ln in _order(shop, oid)["items"] if ln["product_id"] == SVC)
    assert _revise(client, oid, [_as_sent(keep)]).status_code == 200
    return oid, frame


def test_a_piece_off_a_parcel_keeps_its_lineage(client, shop, invoiced):
    oid, frame = _parcel_with_a_piece_removed(client, shop, invoiced)
    order = _order(shop, oid)
    assert _sold_to(shop, oid) == ["SU-FR-A"], "the parcel holds it"
    (gone,) = order["removed_lines"]
    assert gone["item_id"] == frame["item_id"] and gone["stock_ids"] == ["SU-FR-A"]
    assert gone["removed_from_invoice"] == "BV-INV-1" and gone["status_when_removed"] == "SHIPPED"
    _no_flag_left(shop, oid)


def test_the_returned_piece_comes_back_with_no_money(client, shop, invoiced, counter):
    oid, frame = _parcel_with_a_piece_removed(client, shop, invoiced)
    money = {k: _order(shop, oid).get(k) for k in ("grand_total", "amount_paid", "balance_due", "payments")}
    r = _return_piece(client, oid, frame["item_id"])
    assert r.status_code == 201, r.text
    assert r.json()["net_refund"] == 0.0 and r.json()["goods_only"] is True
    unit = _unit(shop, "SU-FR-A")
    assert (unit["status"], unit.get("order_id")) == ("AVAILABLE", None)
    order = _order(shop, oid)
    assert {k: order.get(k) for k in money} == money
    assert order["removed_lines"][0]["returned_qty"] == 1
    doc = shop["db"].get_collection("returns").find_one({"order_id": oid}, {"_id": 0})
    assert doc["net_refund"] == 0.0 and doc["restock_stock_ids"] == ["SU-FR-A"]
    assert shop["db"].get_collection("credit_note_ledger").count_documents({"order_id": oid}) == 0


def test_a_goods_only_return_never_reverses_the_bills_points(client, shop, invoiced, counter, monkeypatch):
    """#1393 merged with #1397: the goods-only door now finishes through THE
    counter press (_finish_press), whose loyalty step claws the WHOLE bill's earn
    on a return. Nothing was refunded here (the edit already re-gated the
    points), so that step must not run, and the record is never flagged for the
    points sweep."""
    from api.routers import loyalty

    calls = []
    monkeypatch.setattr(loyalty, "reverse_for_return", lambda *a, **k: calls.append(a) or {"ok": True})
    oid, frame = _parcel_with_a_piece_removed(client, shop, invoiced)
    r = _return_piece(client, oid, frame["item_id"])
    assert r.status_code == 201, r.text
    assert r.json()["goods_only"] is True and "Nothing refunded" in r.json()["message"]
    assert calls == [], "no points reversal for a return that refunded nothing"
    doc = shop["db"].get_collection("returns").find_one({"order_id": oid}, {"_id": 0})
    assert doc["goods_only"] is True and doc["loyalty_reversal_failed"] is False


def test_the_same_piece_cannot_come_back_twice(client, shop, invoiced, counter):
    oid, frame = _parcel_with_a_piece_removed(client, shop, invoiced)
    assert _return_piece(client, oid, frame["item_id"]).status_code == 201
    r = _return_piece(client, oid, frame["item_id"])
    assert r.status_code == 400, r.text
    assert shop["db"].get_collection("returns").count_documents({"order_id": oid}) == 1


def test_a_removed_piece_is_not_returned_with_billed_goods(client, shop, invoiced, counter):
    oid, frame = _parcel_with_a_piece_removed(client, shop, invoiced)
    keep = _order(shop, oid)["items"][0]
    r = client.post(
        "/api/v1/returns",
        json={"order_id": oid, "return_type": "RETURN",
              "items": [{"order_item_id": frame["item_id"], "return_qty": 1, "unit_price": 0},
                        {"order_item_id": keep["item_id"], "return_qty": 1, "unit_price": 200}]},
        headers=_token(ADMIN),
    )
    assert r.status_code == 400, r.text
    assert _sold_to(shop, oid) == ["SU-FR-A"]


def test_a_lowered_quantity_on_a_parcel_gets_its_own_lineage_id(client, shop, invoiced, counter):
    oid = _shipped_bill(shop, invoiced, [_line(FR, stock_id="SU-FR-A", quantity=2)])
    assert len(_sold_to(shop, oid)) == 2
    stored = _order(shop, oid)["items"][0]
    assert _revise(client, oid, [_as_sent(stored, quantity=1)]).status_code == 200
    (gone,) = _order(shop, oid)["removed_lines"]
    assert gone["item_id"] != stored["item_id"] and gone["quantity"] == 1
    assert gone["stock_ids"] == ["SU-FR-B"], "the piece the line no longer bills, by name"
    assert _return_piece(client, oid, gone["item_id"]).status_code == 201
    assert _sold_to(shop, oid) == ["SU-FR-A"]


def test_a_failed_give_back_of_an_unsaved_edit_is_recoverable(client, shop, cells, door, tasks, monkeypatch):
    """The edit never saved and its give-back failed too: nothing strands silently."""
    from api.routers import lens_stock as stock_router
    from database.repositories.order_repository import OrderRepository
    from database.repositories.product_repository import StockRepository

    cells(on_hand=5)
    oid = door.arm(_saved_bill(client, shop, [_line(SVC)]))
    keep = _as_sent(_order(shop, oid)["items"][0])

    def dead_units(self, *a, **k):
        raise TimeoutError("stock store gone")

    async def dead_cells(*a, **k):
        raise TimeoutError("lens store gone")

    with monkeypatch.context() as m:
        m.setattr(OrderRepository, "update_if", lambda *a, **k: False)
        m.setattr(StockRepository, "release_sold_units_for_order", dead_units)
        m.setattr(stock_router, "release_cell", dead_cells)
        r = door.press(oid, [keep, _lens(), _line(FR, stock_id="SU-FR-A")])
        assert r.status_code == 409, r.text
        assert _op_states(shop, oid) == ["OPEN"], "the record of what it still holds"
        assert (_unit(shop, "SU-FR-A")["status"], cells.read()) == ("SOLD", (5, 1))
        assert _sweep(shop)["tasks"] == 1
    assert _order(shop, oid)[FLAG] is True
    assert tasks.count_documents({"source_ref": f"order_stock_unsettled:{oid}"}) == 1
    assert _sweep(shop)["given_back"] == 1
    assert (_unit(shop, "SU-FR-A")["status"], cells.read()) == ("AVAILABLE", (5, 0))
    _no_flag_left(shop, oid)
    assert tasks.find_one({"source_ref": f"order_stock_unsettled:{oid}"})["status"] == "COMPLETED"


# ---------------------------------------------------------------------------
# R -- REUSE THE FIRST NUMBER (owner ruling 2026-11-07)
# ---------------------------------------------------------------------------


@pytest.fixture
def serials(shop, monkeypatch):
    from database.repositories.order_repository import OrderRepository

    minted = []

    def mint(self, *a, **k):
        minted.append(f"BV-INV-REV-{len(minted) + 1}")
        return minted[-1]

    monkeypatch.setattr(OrderRepository, "next_invoice_number", mint)
    return minted


def _revisions(shop, oid):
    return list(shop["db"].get_collection("revised_invoices").find({"order_id": oid}, {"_id": 0}))


def _revised_bill(client, shop, invoiced, serials):
    oid = invoiced([_line(FR, stock_id="SU-FR-A"), _line(SVC)])
    keep = next(ln for ln in _order(shop, oid)["items"] if ln["product_id"] == SVC)
    return oid, [_as_sent(keep)]


def test_an_identical_retry_after_a_lost_reply_is_the_first_revision(
    client, shop, invoiced, serials, monkeypatch
):
    from database.repositories.order_repository import OrderRepository

    oid, lines = _revised_bill(client, shop, invoiced, serials)
    real = OrderRepository.update_if

    def lost(self, key, expected, data, *a, **k):
        answer = real(self, key, expected, data, *a, **k)
        if "items" in data:
            raise TimeoutError("reply lost")
        return answer

    quiet = type(client)(client.app, raise_server_exceptions=False)
    body = {"reason": "correcting this bill", "items": lines, "mode": "REVISED_INVOICE"}
    with monkeypatch.context() as m:
        m.setattr(OrderRepository, "update_if", lost)
        r = quiet.put(f"/api/v1/orders/{oid}/superadmin-invoice-change", json=body, headers=_token(ADMIN))
    assert r.status_code >= 500
    first = _order(shop, oid)
    r = client.put(f"/api/v1/orders/{oid}/superadmin-invoice-change", json=body, headers=_token(ADMIN))
    assert r.status_code == 200, r.text
    answer = r.json()
    assert answer["revised_invoice_number"] == "BV-INV-REV-1"
    assert answer["original_invoice_number"] == "BV-INV-1"
    assert answer["revision_id"] == first["invoice_revision_id"]
    assert serials == ["BV-INV-REV-1"], "no spare serial"
    assert len(_revisions(shop, oid)) == 1
    assert _order(shop, oid)["invoice_number"] == "BV-INV-REV-1"
    assert _unit(shop, "SU-FR-A")["status"] == "AVAILABLE"


def test_a_retry_with_the_reason_retyped_is_still_the_first_revision(
    client, shop, invoiced, serials, monkeypatch
):
    """Codex's round-4 probe retries with a new reason text: the bill it asks for
    is the same, so the number is too (owner ruling 2026-11-07)."""
    from database.repositories.order_repository import OrderRepository

    oid, lines = _revised_bill(client, shop, invoiced, serials)
    real = OrderRepository.update_if

    def lost(self, key, expected, data, *a, **k):
        answer = real(self, key, expected, data, *a, **k)
        if "items" in data:
            raise TimeoutError("reply lost")
        return answer

    quiet = type(client)(client.app, raise_server_exceptions=False)
    body = {"reason": "first try at this", "items": lines, "mode": "REVISED_INVOICE"}
    with monkeypatch.context() as m:
        m.setattr(OrderRepository, "update_if", lost)
        r = quiet.put(f"/api/v1/orders/{oid}/superadmin-invoice-change", json=body, headers=_token(ADMIN))
    assert r.status_code >= 500
    r = client.put(
        f"/api/v1/orders/{oid}/superadmin-invoice-change",
        json={**body, "reason": "retyped after the error"}, headers=_token(ADMIN),
    )
    assert r.status_code == 200, r.text
    assert r.json()["revised_invoice_number"] == "BV-INV-REV-1"
    assert serials == ["BV-INV-REV-1"], "no spare serial"
    assert len(_revisions(shop, oid)) == 1


def test_a_save_that_never_landed_keeps_its_number_for_the_retry(
    client, shop, invoiced, serials, monkeypatch
):
    from database.repositories.order_repository import OrderRepository

    oid, lines = _revised_bill(client, shop, invoiced, serials)

    def failed(self, *a, **k):
        raise TimeoutError("write failed")

    quiet = type(client)(client.app, raise_server_exceptions=False)
    body = {"reason": "correcting this bill", "items": lines, "mode": "REVISED_INVOICE"}
    with monkeypatch.context() as m:
        m.setattr(OrderRepository, "update_if", failed)
        r = quiet.put(f"/api/v1/orders/{oid}/superadmin-invoice-change", json=body, headers=_token(ADMIN))
    assert r.status_code >= 500
    assert _order(shop, oid)["invoice_number"] == "BV-INV-1"
    r = client.put(f"/api/v1/orders/{oid}/superadmin-invoice-change", json=body, headers=_token(ADMIN))
    assert r.status_code == 200, r.text
    assert serials == ["BV-INV-REV-1"]
    assert _order(shop, oid)["invoice_number"] == "BV-INV-REV-1"
    assert len(_revisions(shop, oid)) == 1


def test_a_different_edit_gets_a_new_number(client, shop, invoiced, serials):
    oid, lines = _revised_bill(client, shop, invoiced, serials)
    assert _revise(client, oid, lines).status_code == 200
    r = _revise(client, oid, [{**lines[0], "unit_price": 150.0}])
    assert r.status_code == 200, r.text
    assert r.json()["original_invoice_number"] == "BV-INV-REV-1"
    assert r.json()["revised_invoice_number"] == "BV-INV-REV-2"
    assert len(_revisions(shop, oid)) == 2


def test_the_first_edit_again_after_another_is_a_new_revision(client, shop, invoiced, serials):
    oid, lines = _revised_bill(client, shop, invoiced, serials)
    assert _revise(client, oid, lines).status_code == 200
    other = [{**lines[0], "unit_price": 150.0}]
    assert _revise(client, oid, other).status_code == 200
    r = _revise(client, oid, lines)
    assert r.status_code == 200, r.text
    assert r.json()["revised_invoice_number"] == "BV-INV-REV-3"


def test_a_refused_revision_is_recorded_unused_and_not_reused(client, shop, invoiced, serials, monkeypatch):
    oid, lines = _revised_bill(client, shop, invoiced, serials)
    with monkeypatch.context() as m:
        _pay_during_the_save(shop, m, oid, 200.0)
        r = _revise(client, oid, lines)
    assert r.status_code == 409, r.text
    assert [row["status"] for row in _revisions(shop, oid)] == ["REFUSED_SERIAL_UNUSED"]
    assert _revise(client, oid, lines).status_code == 200
    assert _order(shop, oid)["invoice_number"] == "BV-INV-REV-2"


# ---------------------------------------------------------------------------
# 9 -- Codex round 5 (12 Nov): the serial rule on a removed piece, the
# customer change, and an unreadable revision link. (The removed piece's
# durable record runs on real Mongo: test_removed_goods_return_native.py.)
# ---------------------------------------------------------------------------


def test_a_wrong_serial_on_a_removed_piece_is_refused_like_a_billed_one(client, shop, invoiced, counter):
    """P2b: the removed-goods door entered before the serial guard, so a wrong
    scan freed the original unit (201). The guard now runs before EITHER door."""
    shop["db"].get_collection("stock_units").update_one({"stock_id": "SU-FR-A"}, {"$set": {"serial": "SN-A"}})
    oid, frame = _parcel_with_a_piece_removed(client, shop, invoiced)
    r = _return_piece(client, oid, frame["item_id"], serial="WRONG-PIECE")
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["reason"] == "SERIAL_MISMATCH"
    unit = _unit(shop, "SU-FR-A")
    assert (unit["status"], unit.get("order_id")) == ("SOLD", oid)
    assert not _order(shop, oid)["removed_lines"][0].get("returned_qty")
    assert shop["db"].get_collection("returns").count_documents({"order_id": oid}) == 0
    r = _return_piece(client, oid, frame["item_id"], serial="sn-a")
    assert r.status_code == 201, r.text
    assert _unit(shop, "SU-FR-A")["status"] == "AVAILABLE"


@pytest.fixture
def other_customer(shop):
    shop["db"].get_collection("customers").insert_one(
        {"customer_id": "cust-other", "name": "Ravi", "mobile": "9100000072", "phone": "9100000072"})
    return "cust-other"


def test_moving_a_bill_to_another_customer_rechecks_its_prescription(client, shop, cells, door, other_customer):
    """P2c: an unchanged Rx line stayed on the bill when its customer changed (200).
    The till's ownership rule now runs on every Rx line when the customer moves."""
    oid, stored = _lens_bill(client, shop, cells)
    door.arm(oid)
    bill = _order(shop, oid)
    lines = [_other_line(shop, oid), _lens_sent(stored)]
    r = _edit(client, oid, lines, route=door.name, customer_id=other_customer, **DOORS[door.name])
    assert r.status_code == 422, r.text
    assert "does not belong" in r.json()["detail"]
    assert _order(shop, oid) == bill
    assert cells.read() == (5, 1)


def test_a_customer_correction_with_that_customers_rx_saves(client, shop, cells, door, other_customer):
    shop["db"].get_collection("prescriptions").insert_one(
        {"prescription_id": "RX-OTHER-1", "customer_id": other_customer, "prescription_date": "2026-11-01"})
    oid, stored = _lens_bill(client, shop, cells)
    door.arm(oid)
    lines = [_other_line(shop, oid), _lens_sent(stored, prescription_id="RX-OTHER-1")]
    r = _edit(client, oid, lines, route=door.name, customer_id=other_customer, **DOORS[door.name])
    assert r.status_code == 200, r.text
    saved = _order(shop, oid)
    assert saved["customer_id"] == other_customer
    assert _lens_line(shop, oid)["prescription_id"] == "RX-OTHER-1"


def test_a_price_only_correction_of_an_old_rx_line_needs_no_new_check(client, shop, cells, door):
    """Same customer, nothing clinical changed: a historical Rx line whose Rx is
    no longer on file still takes a price correction."""
    oid, stored = _lens_bill(client, shop, cells)
    door.arm(oid)
    shop["db"].get_collection("prescriptions").delete_many({"prescription_id": "RX-PSI-1"})
    r = _edit(client, oid, [_other_line(shop, oid), _lens_sent(stored, unit_price=900.0)],
              route=door.name, customer_id="cust-psi", **DOORS[door.name])
    assert r.status_code == 200, r.text


def test_an_unreadable_revision_link_takes_no_second_number(client, shop, invoiced, serials, monkeypatch):
    """P2d: a failed read of the saved link was read as 'no revision', so the
    retry minted a second number. It refuses (503) and takes nothing; the next
    retry reuses the first number (owner ruling 2026-11-07)."""
    import mongomock
    from database.repositories.order_repository import OrderRepository

    oid, lines = _revised_bill(client, shop, invoiced, serials)

    def failed(self, *a, **k):
        raise TimeoutError("write failed")

    quiet = type(client)(client.app, raise_server_exceptions=False)
    body = {"reason": "correcting this bill", "items": lines, "mode": "REVISED_INVOICE"}
    url = f"/api/v1/orders/{oid}/superadmin-invoice-change"
    with monkeypatch.context() as m:
        m.setattr(OrderRepository, "update_if", failed)
        assert quiet.put(url, json=body, headers=_token(ADMIN)).status_code >= 500
    assert serials == ["BV-INV-REV-1"] and len(_revisions(shop, oid)) == 1
    real_find_one = mongomock.collection.Collection.find_one

    def unreadable(self, *a, **k):
        if self.name == "revised_invoices":
            raise TimeoutError("link row unreadable")
        return real_find_one(self, *a, **k)

    with monkeypatch.context() as m:
        m.setattr(mongomock.collection.Collection, "find_one", unreadable)
        r = quiet.put(url, json={**body, "reason": "retyped"}, headers=_token(ADMIN))
    assert r.status_code == 503, r.text
    assert serials == ["BV-INV-REV-1"], "no second number"
    assert _order(shop, oid)["invoice_number"] == "BV-INV-1"
    assert [row["revised_invoice_number"] for row in _revisions(shop, oid)] == ["BV-INV-REV-1"]
    assert _unit(shop, "SU-FR-A")["status"] == "SOLD", "the refused press moved nothing"
    r = client.put(url, json=body, headers=_token(ADMIN))
    assert r.status_code == 200, r.text
    assert r.json()["revised_invoice_number"] == "BV-INV-REV-1"
    assert serials == ["BV-INV-REV-1"] and len(_revisions(shop, oid)) == 1
    assert _order(shop, oid)["invoice_number"] == "BV-INV-REV-1"
    assert _unit(shop, "SU-FR-A")["status"] == "AVAILABLE"


# ---------------------------------------------------------------------------
# Codex round 6 (2026-11-14) P1 -- a lapsed edit lease let a second runner
# release one lens twice, taking another bill's reservation with it
# ---------------------------------------------------------------------------


from tests.test_order_edit_stock_identity import CELL  # noqa: E402

ADMIN_USER = {"user_id": "u-admin", "username": "admin", "roles": ["SUPERADMIN"],
              "store_ids": [STORE], "active_store_id": STORE}


def _release_audits(shop, source_prefix):
    return [row for row in shop["db"].get_collection("lens_stock_audit").find({"action": "release"})
            if str(row.get("source_id") or "").startswith(source_prefix)]


@pytest.mark.parametrize("takeover", ["second edit", "sweep"])
def test_a_lapsed_lease_never_releases_another_bills_lens(client, shop, cells, monkeypatch, takeover):
    """Bill A's edit drops its lens and stalls just before the cell write; its
    lease lapses and a second runner (the next edit of A, or the sweep) takes the
    row over and releases the lens. The first runner then wakes. Before the fix
    both writes landed: reserved fell to 0 while bill B still held one lens, with
    two release records for one source."""
    from api.routers import lens_stock as stock_router
    from api.routers.orders import edit_ops

    oid, stored = _lens_bill(client, shop, cells)
    other = _saved_bill(client, shop, [_line(SVC)])
    assert _edit(client, other, [_as_sent(_order(shop, other)["items"][0]), _lens()]).status_code == 200
    assert cells.read() == (5, 2)
    ops = shop["db"].get_collection("order_edit_ops")
    real, fired = stock_router.release_cell, []

    async def stall_then_takeover(lens_line_id, payload, user):
        if not fired and str(payload.source_id).startswith(oid):
            fired.append(payload.source_id)
            ops.update_many({"order_id": oid, "state": "OPEN"}, {"$set": {
                "lease_until": utc_now_naive() - timedelta(seconds=1),
                "created_at": utc_now_naive() - timedelta(hours=1)}})
            if takeover == "sweep":
                await edit_ops.sweep_edit_ops()
            else:
                # another worker: its own client, off this request's event loop
                again = [_as_sent(ln) for ln in _order(shop, oid)["items"]]
                assert _edit(type(client)(client.app), oid, again).status_code == 200
            assert cells.read() == (5, 1), "the second runner released A's lens"
        return await real(lens_line_id, payload, user)

    keep = [_other_line(shop, oid)]
    monkeypatch.setattr(stock_router, "release_cell", stall_then_takeover)
    assert _edit(client, oid, keep).status_code == 200
    monkeypatch.setattr(stock_router, "release_cell", real)
    assert fired
    assert cells.read() == (5, 1), "bill B's reservation must survive the stale runner"
    assert len(_release_audits(shop, oid)) == 1, "one release, one record"
    assert _edit(client, oid, keep).status_code == 200
    _sweep(shop)
    assert cells.read() == (5, 1)
    assert set(_op_states(shop, oid)) <= {"SETTLED", "GIVEN_BACK"}
    _no_flag_left(shop, oid)


@pytest.mark.parametrize("action", ["reserve", "commit", "release"])
def test_one_named_cell_move_lands_once_whoever_runs_it(shop, cells, action):
    """The shared rule under every lens hook: two runners of one named move (a
    stale one and its successor) past the audit pre-check move the cell once,
    and write one record. An unnamed manual move is not fenced."""
    from api.routers import lens_stock as stock_router

    cells(on_hand=10, reserved=3)
    payload = stock_router.ReserveCommitReleasePayload(
        store_id=STORE, sph=-1.0, cyl=0.0, add=None, qty=1, source_id=f"ORD-1#L1#{action}",
    )
    move = getattr(stock_router, f"{action}_cell")
    first = asyncio.run(move(CELL, payload, ADMIN_USER))
    second = asyncio.run(move(CELL, payload, ADMIN_USER))
    assert first["status"] == "success" and second["status"] == "already_applied"
    expected = {"reserve": (10, 4), "commit": (9, 2), "release": (10, 2)}[action]
    assert cells.read() == expected
    rows = list(shop["db"].get_collection("lens_stock_audit").find({"source_id": payload.source_id}))
    assert len(rows) == 1 and rows[0]["action"] == action
    assert "applied_moves" not in second["cell"], "the move memory stays off the API"
    manual = payload.model_copy(update={"source_id": None})
    asyncio.run(move(CELL, manual, ADMIN_USER))
    asyncio.run(move(CELL, manual, ADMIN_USER))
    after = {"reserve": (10, 6), "commit": (7, 0), "release": (10, 0)}[action]
    assert cells.read() == after


def test_a_move_whose_record_was_lost_is_recorded_once_by_its_retry(shop, cells, monkeypatch):
    """The winner moved the cell and died before its record: the retry moves
    nothing and writes the one missing record, with the move's own delta."""
    from api.routers import lens_stock as stock_router

    cells(on_hand=5, reserved=2)
    payload = stock_router.ReserveCommitReleasePayload(
        store_id=STORE, sph=-1.0, cyl=0.0, add=None, qty=1, source_id="ORD-2#L1#release",
    )
    with monkeypatch.context() as m:
        m.setattr(stock_router, "_write_audit", lambda **k: None)
        asyncio.run(stock_router.release_cell(CELL, payload, ADMIN_USER))
    assert cells.read() == (5, 1)
    for _ in range(2):
        assert asyncio.run(stock_router.release_cell(CELL, payload, ADMIN_USER))["status"] == "already_applied"
    assert cells.read() == (5, 1)
    rows = list(shop["db"].get_collection("lens_stock_audit").find({"source_id": payload.source_id}))
    assert [(r["action"], r["delta_reserved"]) for r in rows] == [("release", -1)]


def test_a_runner_whose_lease_was_taken_over_cannot_end_the_row(shop, monkeypatch):
    """The stale runner wakes after a successor took the row: its close or
    hand-back writes nothing; only the holder's token ends the row."""
    from api.routers.orders import edit_ops

    coll = shop["db"].get_collection("order_edit_ops")
    monkeypatch.setattr(edit_ops, "_ops", lambda: coll)
    coll.insert_one({"op_id": "op-stale", "state": "OPEN", "lease_until": None})
    stale, fresh = {"op_id": "op-stale"}, {"op_id": "op-stale"}
    assert edit_ops._take_lease(stale)
    coll.update_one({"op_id": "op-stale"}, {"$set": {"lease_until": utc_now_naive() - timedelta(seconds=1)}})
    assert edit_ops._take_lease(fresh)
    edit_ops._end(stale, None)
    row = coll.find_one({"op_id": "op-stale"})
    assert row["lease_until"] is not None and row["lease_token"] == fresh["lease_token"], "hand-back refused"
    edit_ops._end(stale, "SETTLED")
    assert coll.find_one({"op_id": "op-stale"})["state"] == "OPEN", "a stale close writes nothing"
    edit_ops._end(fresh, "SETTLED")
    assert coll.find_one({"op_id": "op-stale"})["state"] == "SETTLED"


# ---------------------------------------------------------------------------
# D61 -- a save that stalls past the sweep lands no line whose stock went back
# ---------------------------------------------------------------------------


def _stall_save_past_the_sweep(shop, monkeypatch, oid):
    """The press has taken its stock and sleeps before its save for longer than
    the sweep's window: the scheduler (another worker, its own loop) ticks with
    the op aged, then the save goes ahead. Returns what the shelf held mid-stall."""
    from concurrent.futures import ThreadPoolExecutor

    from api.routers.orders import edit_ops
    from database.repositories.order_repository import OrderRepository

    real, seen = OrderRepository.update_if, []

    def stalled(self, key, expected, data, *a, **k):
        if key == oid and "items" in data and not seen:
            shop["db"].get_collection("order_edit_ops").update_many(
                {"order_id": oid, "state": "OPEN"},
                {"$set": {"created_at": utc_now_naive() - timedelta(hours=1), "lease_until": None}},
            )
            with ThreadPoolExecutor(1) as pool:
                seen.append(pool.submit(asyncio.run, edit_ops.sweep_edit_ops()).result())
        return real(self, key, expected, data, *a, **k)

    monkeypatch.setattr(OrderRepository, "update_if", stalled)
    return seen


def stalled_save_case(client, shop, cells, door, goods, monkeypatch):
    """Shared by the in-memory suite and the native-Mongo file."""
    from database.repositories.order_repository import OrderRepository

    cells(on_hand=5)
    other = door.arm(_saved_bill(client, shop, [_line(SVC)]))
    if goods == "lens":
        assert door.press(other, [_as_sent(_order(shop, other)["items"][0]), _lens()]).status_code == 200
    oid = door.arm(_saved_bill(client, shop, [_line(SVC)]))
    before = _order(shop, oid)
    keep = _as_sent(before["items"][0])
    new = _lens() if goods == "lens" else _line(FR, stock_id="SU-FR-A")
    real = OrderRepository.update_if
    seen = _stall_save_past_the_sweep(shop, monkeypatch, oid)
    quiet = type(client)(client.app, raise_server_exceptions=False)
    r = quiet.put(f"/api/v1/orders/{oid}/{door.name}",
                  json={"reason": "correcting this bill", "items": [keep, new], **DOORS[door.name]},
                  headers=_token(ADMIN))
    monkeypatch.setattr(OrderRepository, "update_if", real)
    assert seen and seen[0]["given_back"] == 1, seen
    # Before D61 the late save landed (200): a bill line holding no stock.
    assert r.status_code == 409, r.text
    after = _order(shop, oid)
    assert after["items"] == before["items"] and after["grand_total"] == before["grand_total"]
    assert after.get("invoice_number") == before.get("invoice_number")
    assert _op_states(shop, oid) == ["GIVEN_BACK"]
    if goods == "lens":
        assert cells.read() == (5, 1), "only the other bill's lens is held"
    else:
        assert _unit(shop, "SU-FR-A")["status"] == "AVAILABLE"
    # The same edit pressed again takes its stock afresh and lands.
    again = door.press(oid, [keep, new])
    assert again.status_code == 200, again.text
    if goods == "lens":
        assert cells.read() == (5, 2)
    else:
        assert _sold_to(shop, oid) == ["SU-FR-A"]
    _sweep(shop)
    assert set(_op_states(shop, oid)) == {"GIVEN_BACK", "SETTLED"}
    _no_flag_left(shop, oid)


@pytest.mark.parametrize("goods", ["lens", "frame"])
def test_a_save_stalled_past_the_sweep_lands_no_line_without_stock(client, shop, cells, door, goods, monkeypatch):
    stalled_save_case(client, shop, cells, door, goods, monkeypatch)


def test_a_give_back_that_finds_the_save_landed_settles_instead(client, shop, cells):
    """The other order of the same race: the save lands between the sweep's read
    and its give-back. The give-back finds the op on the bill and settles it: the
    lens stays reserved for the line the bill now carries."""
    from api.routers.orders import edit_ops

    oid, _ = _lens_bill(client, shop, cells)
    op = _ops(shop, oid)[0]
    shop["db"].get_collection("order_edit_ops").update_one(
        {"op_id": op["op_id"]}, {"$set": {"state": "OPEN", "lease_until": None}})
    assert asyncio.run(edit_ops.give_back(op)) is True
    assert cells.read() == (5, 1), "a landed lens is never given back"
    assert _op_states(shop, oid) == ["SETTLED"]
    assert op["op_id"] not in (_order(shop, oid).get("voided_edit_ops") or [])


def _stall_take_past_the_sweep(shop, monkeypatch, oid, where):
    """The press has written its op and sleeps BEFORE (or partway through) its
    take for longer than the sweep's window: the sweep gives the op back while it
    holds nothing, then the take lands. Returns what the sweep reported."""
    from concurrent.futures import ThreadPoolExecutor

    from api.routers.orders import admin_edit, edit_ops
    from api.services import lens_stock_hook

    seen = []

    def tick():
        if seen:
            return
        shop["db"].get_collection("order_edit_ops").update_many(
            {"order_id": oid, "state": "OPEN"},
            {"$set": {"created_at": utc_now_naive() - timedelta(hours=1), "lease_until": None}},
        )
        with ThreadPoolExecutor(1) as pool:
            seen.append(pool.submit(asyncio.run, edit_ops.sweep_edit_ops()).result())

    if where == "before the take":
        real_reserve = lens_stock_hook.reserve_for_order_item

        async def stalled_reserve(*, order_id, **k):
            if order_id == oid:
                tick()
            return await real_reserve(order_id=order_id, **k)

        monkeypatch.setattr(lens_stock_hook, "reserve_for_order_item", stalled_reserve)
    else:
        real_claim = admin_edit._claim_units

        def stalled_claim(order_id, *a, **k):
            if order_id == oid:
                tick()
            return real_claim(order_id, *a, **k)

        monkeypatch.setattr(admin_edit, "_claim_units", stalled_claim)
    return seen


def stalled_take_case(client, shop, cells, door, where, monkeypatch):
    """Shared by the in-memory suite and the native-Mongo file. Before the fix the
    press's own give-back found the row already GIVEN_BACK, could not take its
    lease and released nothing: a lens reserved and a frame SOLD to a bill that
    bills neither, with nothing left to reconcile them."""
    cells(on_hand=5)
    other = door.arm(_saved_bill(client, shop, [_line(SVC)]))
    assert door.press(other, [_as_sent(_order(shop, other)["items"][0]), _lens()]).status_code == 200
    oid = door.arm(_saved_bill(client, shop, [_line(SVC)]))
    before = _order(shop, oid)
    lines = [_as_sent(before["items"][0]), _lens(), _line(FR, stock_id="SU-FR-A")]
    quiet = type(client)(client.app, raise_server_exceptions=False)
    with monkeypatch.context() as m:
        seen = _stall_take_past_the_sweep(shop, m, oid, where)
        r = quiet.put(f"/api/v1/orders/{oid}/{door.name}",
                      json={"reason": "correcting this bill", "items": lines, **DOORS[door.name]},
                      headers=_token(ADMIN))
    assert seen and seen[0]["given_back"] == 1, seen
    assert r.status_code == 409, r.text
    after = _order(shop, oid)
    assert after["items"] == before["items"] and after["grand_total"] == before["grand_total"]
    assert cells.read() == (5, 1), "only the other bill's lens is held"
    assert _unit(shop, "SU-FR-A")["status"] == "AVAILABLE", "no piece stays SOLD to a bill that lacks it"
    _sweep(shop)
    assert cells.read() == (5, 1) and _unit(shop, "SU-FR-A")["status"] == "AVAILABLE"
    again = door.press(oid, lines)
    assert again.status_code == 200, again.text
    assert cells.read() == (5, 2) and _sold_to(shop, oid) == ["SU-FR-A"]
    _sweep(shop)
    assert cells.read() == (5, 2)
    assert set(_op_states(shop, oid)) == {"GIVEN_BACK", "SETTLED"}
    _no_flag_left(shop, oid)


@pytest.mark.parametrize("where", ["before the take", "between the takes"])
def test_a_take_that_lands_after_the_sweep_gave_back_goes_back(client, shop, cells, door, where, monkeypatch):
    stalled_take_case(client, shop, cells, door, where, monkeypatch)


@pytest.mark.parametrize("where", ["before the take", "between the takes"])
def test_a_take_after_the_sweep_whose_press_died_is_swept_back(client, shop, cells, where, monkeypatch):
    """The same stall, and the press then dies before its own give-back runs (the
    process is gone, no handler). D77: no window. A lens the op had not reserved
    when the sweep gave it back was voided on its cell, so the late reserve is
    refused and nothing is held. A unit cannot be voided ahead (first-available),
    so one claimed after the give-back is found by the sweep however old the op
    is (here 30 days: the old one-day re-run would have missed it)."""
    from api.routers.orders import admin_edit, edit_ops

    cells(on_hand=5)
    oid = _saved_bill(client, shop, [_line(SVC)])
    before = _order(shop, oid)
    lines = [_as_sent(before["items"][0]), _lens(), _line(FR, stock_id="SU-FR-A")]
    quiet = type(client)(client.app, raise_server_exceptions=False)

    async def died(op):
        return False

    with monkeypatch.context() as m:
        seen = _stall_take_past_the_sweep(shop, m, oid, where)
        m.setattr(admin_edit, "give_back", died)
        r = quiet.put(f"/api/v1/orders/{oid}/superadmin-edit",
                      json={"reason": "correcting this bill", "items": lines}, headers=_token(ADMIN))
    assert seen and r.status_code == 409, r.text
    assert cells.read() == (5, 0), "the late reserve was refused (or given back by the sweep)"
    stranded = where == "between the takes"
    assert _unit(shop, "SU-FR-A")["status"] == ("SOLD" if stranded else "AVAILABLE")
    shop["db"].get_collection("order_edit_ops").update_many(
        {"order_id": oid}, {"$set": {"created_at": utc_now_naive() - timedelta(days=30)}})
    asyncio.run(edit_ops.sweep_edit_ops())
    assert _unit(shop, "SU-FR-A")["status"] == "AVAILABLE", "the stranded frame went back"
    assert cells.read() == (5, 0)
    assert _op_states(shop, oid) == ["GIVEN_BACK"]
    assert _order(shop, oid)["items"] == before["items"]
    asyncio.run(edit_ops.sweep_edit_ops())
    assert cells.read() == (5, 0) and _unit(shop, "SU-FR-A")["status"] == "AVAILABLE", "a repeat moves nothing"
    _no_flag_left(shop, oid)


def test_a_save_that_lands_under_the_sweep_raises_no_false_flag(client, shop, cells, monkeypatch):
    """The sweep reads the bill before the save lands; its give-back then finds the
    op on the bill and settles, but the press's own settle holds the row. Before
    the fix the sweep took that for a failed give-back and flagged a bill whose
    lens is held exactly as billed: a false P1 'stock did not settle' Task."""
    from api.routers.orders import edit_ops
    from database.repositories.order_repository import OrderRepository

    oid, _ = _lens_bill(client, shop, cells)
    op = _ops(shop, oid)[0]
    shop["db"].get_collection("order_edit_ops").update_one({"op_id": op["op_id"]}, {"$set": {
        "state": "OPEN", "created_at": utc_now_naive() - timedelta(hours=1),
        "lease_until": utc_now_naive() + timedelta(seconds=60)}})
    real, stale = OrderRepository.find_by_id, []

    def read_before_the_save(self, key, *a, **k):
        bill = real(self, key, *a, **k)
        if key == oid and not stale and bill:
            stale.append(True)
            return {**bill, "edit_ops": []}
        return bill

    monkeypatch.setattr(OrderRepository, "find_by_id", read_before_the_save)
    out = asyncio.run(edit_ops.sweep_edit_ops())
    monkeypatch.setattr(OrderRepository, "find_by_id", real)
    assert stale and out["given_back"] == 0, out
    assert not _order(shop, oid).get(FLAG), "no false flag on a bill that holds its lens"
    assert cells.read() == (5, 1)
    assert op["op_id"] not in (_order(shop, oid).get("voided_edit_ops") or [])


# ---------------------------------------------------------------------------
# Codex round 7 (15 Nov 2026) and D77 -- every stale runner is fenced at the
# write it makes, with no window
# ---------------------------------------------------------------------------


def test_a_stale_removal_never_frees_the_piece_sold_again_to_this_bill(client, shop, door, monkeypatch):
    """r7 P1: edit 1 takes the frame off and stalls just before its release; its
    lease lapses, edit 2 recovers the removal (the frame goes back once) and puts
    the very same frame back on the bill. Edit 1 then wakes. Before the fix its
    release (same order, SOLD, same stock_id) freed the re-sold frame: a billed
    piece on the shelf, which a second bill then sold."""
    from database.repositories.product_repository import StockRepository

    oid = door.arm(_saved_bill(client, shop, [_line(FR, stock_id="SU-FR-A"), _line(SVC)]))
    svc = _as_sent(next(ln for ln in _order(shop, oid)["items"] if ln["product_id"] == SVC))
    ops = shop["db"].get_collection("order_edit_ops")
    real, fired = StockRepository.release_sold_units_for_order, []

    def stalled(self, order_id, *a, **k):
        if order_id == oid and k.get("stock_id") == "SU-FR-A" and not fired:
            fired.append(True)
            ops.update_many({"order_id": oid, "state": "OPEN"},
                            {"$set": {"lease_until": utc_now_naive() - timedelta(seconds=1)}})
            other = type(client)(client.app)  # another worker
            now = [_as_sent(ln) for ln in _order(shop, oid)["items"]]
            assert _edit(other, oid, now, route=door.name, **DOORS[door.name]).status_code == 200
            assert _unit(shop, "SU-FR-A")["status"] == "AVAILABLE", "edit 2 recovered the removal"
            again = [*now, _line(FR, stock_id="SU-FR-A")]
            assert _edit(other, oid, again, route=door.name, **DOORS[door.name]).status_code == 200
            assert _sold_to(shop, oid) == ["SU-FR-A"]
        return real(self, order_id, *a, **k)

    monkeypatch.setattr(StockRepository, "release_sold_units_for_order", stalled)
    assert door.press(oid, [svc]).status_code == 200
    monkeypatch.setattr(StockRepository, "release_sold_units_for_order", real)
    assert fired
    bill = _order(shop, oid)
    assert any(ln.get("stock_id") == "SU-FR-A" for ln in bill["items"])
    assert _sold_to(shop, oid) == ["SU-FR-A"], "the stale runner freed the re-sold frame"
    _no_flag_left(shop, oid)
    assert door.press(oid, [_as_sent(ln) for ln in bill["items"]]).status_code == 200
    _sweep(shop)
    _sweep(shop)
    assert _sold_to(shop, oid) == ["SU-FR-A"]
    assert set(_op_states(shop, oid)) <= {"SETTLED"}
    assert _sell(client, [_line(FR, stock_id="SU-FR-A")]).status_code == 409, "no second bill sells it"


def test_a_reservation_whose_record_was_lost_still_goes_back(client, shop, cells, door, monkeypatch):
    """r7 P2: the lens's reserve moved the cell but its separate record was lost.
    Before the fix the removal read the missing record as "never reserved",
    skipped the release and settled: reserved 1 for a bill that owes no lens,
    for good. The cell's own move memory is the proof now; the record is
    written late, once."""
    from api.routers import lens_stock as stock_router

    cells(on_hand=5)
    oid = door.arm(_saved_bill(client, shop, [_line(SVC)]))
    keep = _as_sent(_order(shop, oid)["items"][0])
    real, lost = stock_router._write_audit, []

    def drop_reserve_record(**k):
        if k.get("action") == "reserve" and not lost:
            lost.append(k.get("source_id"))
            return None
        return real(**k)

    with monkeypatch.context() as m:
        m.setattr(stock_router, "_write_audit", drop_reserve_record)
        assert door.press(oid, [keep, _lens()]).status_code == 200
    assert lost and cells.read() == (5, 1)
    assert door.press(oid, [keep]).status_code == 200
    assert cells.read() == (5, 0), "the lens went back although its record was lost"
    assert door.press(oid, [keep]).status_code == 200
    _sweep(shop)
    _sweep(shop)
    assert cells.read() == (5, 0)
    rows = [(r["action"], r["delta_reserved"]) for r in shop["db"].get_collection("lens_stock_audit").find(
        {"source_id": {"$regex": f"^{oid}#"}})]
    assert sorted(rows) == [("release", -1), ("reserve", 1)], rows
    assert set(_op_states(shop, oid)) == {"SETTLED"}
    _no_flag_left(shop, oid)


def test_a_cell_that_cannot_be_read_is_not_nothing_to_release(client, shop, cells, monkeypatch):
    """The read that decides "was it reserved" fails: the release is 'failed', the
    edit stays OPEN and flagged, and the sweep finishes it. Never a settle on a
    guess (a read failure turning into a false empty)."""
    from api.routers import lens_stock as stock_router

    oid, _ = _lens_bill(client, shop, cells)
    shop["db"].get_collection("lens_stock_audit").delete_many({"action": "reserve"})
    keep = [_other_line(shop, oid)]

    def dark(*_a, **_k):
        raise TimeoutError("the cell cannot be read")

    with monkeypatch.context() as m:
        m.setattr(stock_router, "cell_doc", dark)
        assert _edit(client, oid, keep).status_code == 200
    assert cells.read() == (5, 1), "nothing moved on a guess"
    assert "OPEN" in _op_states(shop, oid) and _order(shop, oid)[FLAG] is True
    _sweep(shop)
    assert cells.read() == (5, 0)
    assert set(_op_states(shop, oid)) == {"SETTLED"}
    _no_flag_left(shop, oid)


def test_a_named_move_stays_fenced_after_any_number_of_later_moves(shop, cells):
    """D77: the cell's move memory is kept whole. Before, it kept the last 500
    moves, so a runner stalled across 500 later moves of the same cell moved
    the counter again."""
    from api.routers import lens_stock as stock_router

    cells(on_hand=2000, reserved=0)
    first = stock_router.ReserveCommitReleasePayload(
        store_id=STORE, sph=-1.0, cyl=0.0, add=None, qty=1, source_id="ORD-OLD#L1")
    asyncio.run(stock_router.reserve_cell(CELL, first, ADMIN_USER))
    for n in range(600):
        later = first.model_copy(update={"source_id": f"ORD-{n}#L1"})
        asyncio.run(stock_router.reserve_cell(CELL, later, ADMIN_USER))
    assert cells.read() == (2000, 601)
    assert asyncio.run(stock_router.reserve_cell(CELL, first, ADMIN_USER))["status"] == "already_applied"
    assert cells.read() == (2000, 601), "the old move landed twice"


@pytest.fixture
def ledger(shop, monkeypatch):
    """The real loyalty repositories on this shop's database (real unique _id)."""
    from api.routers import loyalty
    from database.repositories.loyalty_repository import (
        LoyaltyAccountRepository,
        LoyaltyTransactionRepository,
    )

    accounts = LoyaltyAccountRepository(shop["db"].get_collection("loyalty_accounts"))
    txns = LoyaltyTransactionRepository(shop["db"].get_collection("loyalty_transactions"))
    monkeypatch.setattr(loyalty, "get_loyalty_account_repository", lambda: accounts)
    monkeypatch.setattr(loyalty, "get_loyalty_transaction_repository", lambda: txns)
    accounts.find_or_create("cust-rg")
    txns.claim_earn_for_order("cust-rg", "ORD-RG", {
        "txn_id": "earn-rg", "customer_id": "cust-rg", "type": "EARN", "points": 10,
        "order_id": "ORD-RG", "tier_at_earn": "BRONZE", "created_at": utc_now_naive()})
    accounts.adjust_balance("cust-rg", delta_points=40, delta_lifetime_earned=40)

    class Ledger:
        edited = {"order_id": "ORD-RG", "customer_id": "cust-rg", "grand_total": 1000.0,
                  "tax_amount": 0.0, "cart_discount_percent": 40.0,
                  "items": [{"category": "FRAME", "item_total": 1000}]}

        @staticmethod
        def balance():
            return accounts.find_by_id("cust-rg")["balance_points"]

        @staticmethod
        def lifetime():
            return accounts.find_by_id("cust-rg")["lifetime_earned"]

        @staticmethod
        def rows():
            return sorted((t["type"], t["points"]) for t in txns.collection.find({"order_id": "ORD-RG"}))

    return Ledger


def test_two_overlapping_regates_claw_the_earn_once(ledger, monkeypatch):
    """r7 P2 (loyalty): edit 1's regate has read the ledger and stalls before its
    claw row; its lease lapses and edit 2's regate claws. Edit 1 then wakes.
    Before the fix both wrote -10 and both took 10 off the balance: the bill's
    earn +10 -10 -10. The claw's id is its step now, so one lands."""
    from api.routers import loyalty
    from database.repositories.loyalty_repository import LoyaltyTransactionRepository

    real, fired = LoyaltyTransactionRepository.create, []

    def stall(self, data, *a, **k):
        if data.get("edit_regate_of_order_id") == "ORD-RG" and not fired:
            fired.append(True)
            loyalty.regate_earn_after_edit(dict(ledger.edited), user_id="runner-2")
        return real(self, data, *a, **k)

    monkeypatch.setattr(LoyaltyTransactionRepository, "create", stall)
    loyalty.regate_earn_after_edit(dict(ledger.edited), user_id="runner-1")
    monkeypatch.setattr(LoyaltyTransactionRepository, "create", real)
    assert fired
    assert ledger.rows() == [("ADJUST", -10), ("EARN", 10)], "one claw, net zero"
    assert ledger.balance() == 30, "40 less the 10 earned, once"
    loyalty.regate_earn_after_edit(dict(ledger.edited), user_id="runner-3")
    assert ledger.balance() == 30 and len(ledger.rows()) == 2


def test_a_claw_whose_balance_move_was_lost_is_completed_once(ledger, monkeypatch):
    """The claw row landed and its balance move did not (the reply or the process
    was lost). Before the fix the next regate read net 0 and never moved the
    balance: a ledger saying -10 over an account that kept the points."""
    from api.routers import loyalty
    from database.repositories.loyalty_repository import LoyaltyAccountRepository

    def lost(*_a, **_k):
        raise TimeoutError("the balance move was lost")

    with monkeypatch.context() as m:
        m.setattr(loyalty, "_apply_reversal_balance", lambda *a, **k: ("failed", None))
        m.setattr(LoyaltyAccountRepository, "adjust_balance", lost)
        loyalty.regate_earn_after_edit(dict(ledger.edited), user_id="runner-1")
    assert ledger.rows() == [("ADJUST", -10), ("EARN", 10)] and ledger.balance() == 40
    loyalty.regate_earn_after_edit(dict(ledger.edited), user_id="runner-2")
    assert ledger.balance() == 30, "the lost move was completed"
    loyalty.regate_earn_after_edit(dict(ledger.edited), user_id="runner-3")
    assert ledger.balance() == 30 and len(ledger.rows()) == 2, "and never twice"


def test_an_unfinished_claw_keeps_the_edit_open_until_it_lands(client, shop, door, monkeypatch):
    """The edit's claw row landed but its balance move did not (a lost reply).
    Before, settle ignored the regate's answer and closed the op SETTLED: no
    runner ever called the regate for that bill again, so the ledger said -10
    over an account that kept the points. The op now stays OPEN and the sweep's
    re-settle completes it; points already spent stay a person's call."""
    from api.routers import loyalty

    oid = door.arm(_saved_bill(client, shop, [_line(SVC)]))
    calls = []

    def regate(doc, user_id=None):
        calls.append(doc["order_id"])
        return {"ok": False, "reason": "balance_failed"} if len(calls) == 1 else {"ok": True, "clawed": 0}

    monkeypatch.setattr(loyalty, "regate_earn_after_edit", regate)
    lines = [_as_sent(ln, discount_percent=10) for ln in _order(shop, oid)["items"]]
    assert door.press(oid, lines).status_code == 200
    assert _op_states(shop, oid) == ["OPEN"], "an unfinished claw is not settled"
    _no_flag_left(shop, oid)
    _sweep(shop)
    assert len(calls) == 2 and _op_states(shop, oid) == ["SETTLED"]
    monkeypatch.setattr(loyalty, "regate_earn_after_edit",
                        lambda doc, user_id=None: {"ok": False, "reason": "balance_underflow"})
    assert door.press(oid, [_as_sent(ln, discount_percent=20) for ln in _order(shop, oid)["items"]]).status_code == 200
    assert _op_states(shop, oid) == ["SETTLED", "SETTLED"], "spent points: a person's call, not a loop"


# Round 10 (lead's review of head f8b722f0): the claw step id names the net a
# runner read, not its target, so two overlapping runners carrying DIFFERENT
# bills collide on one id. The loser used to report "already clawed" and its
# edit closed SETTLED with the bill's earn still above what the bill now earns.

_HALF = {"cart_discount_percent": 0.0,
         "items": [{"category": "FRAME", "item_total": 500, "discount_percent": 10},
                   {"category": "FRAME", "item_total": 500}]}


@pytest.mark.parametrize("first", ["the smaller claw lands first", "the full claw lands first"])
def test_overlapping_regates_with_different_bills_end_at_the_lowest(ledger, monkeypatch, first):
    """Edit A leaves half the bill eligible, edit B none of it. Both read net 10.
    Whichever lands first, the bill ends at what its latest state earns (0),
    exactly as either serial order would: +10, then claws summing to -10."""
    from api.routers import loyalty
    from database.repositories.loyalty_repository import LoyaltyTransactionRepository

    half, none = {**ledger.edited, **_HALF}, dict(ledger.edited)
    winner, loser = (half, none) if first == "the smaller claw lands first" else (none, half)
    real, fired, mid = LoyaltyTransactionRepository.create, [], []

    def stall(self, data, *a, **k):
        if data.get("edit_regate_of_order_id") == "ORD-RG" and not fired:
            fired.append(True)
            loyalty.regate_earn_after_edit(dict(winner), user_id="runner-2")
            mid.append(sum(p for _, p in ledger.rows()))
        return real(self, data, *a, **k)

    monkeypatch.setattr(LoyaltyTransactionRepository, "create", stall)
    out = loyalty.regate_earn_after_edit(dict(loser), user_id="runner-1")
    monkeypatch.setattr(LoyaltyTransactionRepository, "create", real)
    assert fired and (0 < mid[0] < 10 if winner is half else mid[0] == 0), mid
    assert out["ok"], out
    assert sum(p for _, p in ledger.rows()) == 0, ledger.rows()
    assert ledger.balance() == 30, "40 less the 10 earned, once"
    loyalty.regate_earn_after_edit(dict(none), user_id="runner-3")
    assert ledger.balance() == 30 and sum(p for _, p in ledger.rows()) == 0


def test_a_claw_move_that_fails_again_is_still_owed(ledger, monkeypatch):
    """The row landed, its move failed, and the completing move fails too. Before,
    the second call ignored that answer, read net 0 and said ok (nothing earned):
    settle closed the edit SETTLED over an account that kept the points."""
    from api.routers import loyalty
    from api.routers.orders import edit_ops

    with monkeypatch.context() as m:
        m.setattr(loyalty, "_apply_reversal_balance", lambda *a, **k: ("failed", None))
        first = loyalty.regate_earn_after_edit(dict(ledger.edited), user_id="runner-1")
        second = loyalty.regate_earn_after_edit(dict(ledger.edited), user_id="runner-2")
    assert not first["ok"] and not second["ok"], second
    assert second["reason"] not in edit_ops._LOYALTY_FINAL
    assert ledger.balance() == 40
    assert loyalty.regate_earn_after_edit(dict(ledger.edited), user_id="runner-3")["ok"]
    assert ledger.balance() == 30 and len(ledger.rows()) == 2


def test_a_loser_whose_completing_move_fails_is_still_owed(ledger, monkeypatch):
    """The winner's row landed but its move did not, and the loser's completing
    move fails as well. Before, the loser returned ok (already clawed)."""
    from api.routers import loyalty
    from api.routers.orders import edit_ops
    from database.repositories.loyalty_repository import LoyaltyTransactionRepository

    real, fired = LoyaltyTransactionRepository.create, []

    def stall(self, data, *a, **k):
        if data.get("edit_regate_of_order_id") == "ORD-RG" and not fired:
            fired.append(True)
            loyalty.regate_earn_after_edit(dict(ledger.edited), user_id="runner-2")
        return real(self, data, *a, **k)

    with monkeypatch.context() as m:
        m.setattr(loyalty, "_apply_reversal_balance", lambda *a, **k: ("failed", None))
        m.setattr(LoyaltyTransactionRepository, "create", stall)
        out = loyalty.regate_earn_after_edit(dict(ledger.edited), user_id="runner-1")
    assert fired and not out["ok"] and out["reason"] not in edit_ops._LOYALTY_FINAL, out
    assert loyalty.regate_earn_after_edit(dict(ledger.edited), user_id="runner-3")["ok"]
    assert ledger.balance() == 30 and len(ledger.rows()) == 2


def test_a_claw_row_whose_move_underflowed_stays_owed(ledger, monkeypatch):
    """A redeem lands between the balance check and the claw's move: the row
    stands and the move underflows. Before, that was the final 'balance_underflow'
    and the edit closed SETTLED over a ledger claiming a claw the account never
    took. Now it stays owed (the sweep completes it once the balance covers it);
    an underflow found BEFORE any row (nothing written) stays final, as before."""
    from api.routers import loyalty
    from api.routers.orders import edit_ops

    with monkeypatch.context() as m:
        m.setattr(loyalty, "_apply_reversal_balance", lambda *a, **k: ("underflow", {}))
        out = loyalty.regate_earn_after_edit(dict(ledger.edited), user_id="runner-1")
    assert not out["ok"] and out["reason"] not in edit_ops._LOYALTY_FINAL, out
    assert ledger.rows() == [("ADJUST", -10), ("EARN", 10)] and ledger.balance() == 40
    assert loyalty.regate_earn_after_edit(dict(ledger.edited), user_id="runner-2")["ok"]
    assert ledger.balance() == 30


# Round 11 (lead's review of head c217cdb1): an edit's claw and a full reversal
# (cancel or return) of the same bill read the ledger and wrote with no shared
# fence, so both took the same earn: +10 -10 -10 and 10 points lost.


def _reverse(loyalty, door):
    if door == "cancel":
        return loyalty.reverse_for_cancel("ORD-RG", "cust-rg")
    return loyalty.reverse_for_return("RET-RG", "ORD-RG", "cust-rg")


@pytest.mark.parametrize("door", ["cancel", "return"])
@pytest.mark.parametrize("paused", ["the edit claw", "the reversal"])
def test_an_edit_claw_and_a_reversal_take_the_earn_once(ledger, monkeypatch, door, paused):
    """One runner has read the ledger and is paused at its row; the other runs to
    the end; the first resumes. Either way the bill's earn is taken once."""
    from api.routers import loyalty
    from database.repositories.loyalty_repository import LoyaltyTransactionRepository

    real, fired = LoyaltyTransactionRepository.create, []
    is_claw = (lambda d: d.get("edit_regate_of_order_id") == "ORD-RG") if paused == "the edit claw" \
        else (lambda d: d.get("reversal_of_order_id") == "ORD-RG")

    def stall(self, data, *a, **k):
        if is_claw(data) and not fired:
            fired.append(True)
            other = _reverse(loyalty, door) if paused == "the edit claw" else \
                loyalty.regate_earn_after_edit(dict(ledger.edited), user_id="runner-2")
            assert other["ok"], other
        return real(self, data, *a, **k)

    monkeypatch.setattr(LoyaltyTransactionRepository, "create", stall)
    first = loyalty.regate_earn_after_edit(dict(ledger.edited), user_id="runner-1") \
        if paused == "the edit claw" else _reverse(loyalty, door)
    monkeypatch.setattr(LoyaltyTransactionRepository, "create", real)
    assert fired and first["ok"], first
    assert sum(p for _, p in ledger.rows()) == 0, ledger.rows()
    assert ledger.balance() == 30, "40 less the 10 earned, once"
    assert ledger.lifetime() == 30, "lifetime earned falls by 10, once"
    # Every retry and every later runner leaves it there.
    loyalty.regate_earn_after_edit(dict(ledger.edited), user_id="runner-3")
    assert _reverse(loyalty, door)["ok"]
    assert ledger.balance() == 30 and sum(p for _, p in ledger.rows()) == 0


@pytest.mark.parametrize("when", ["before the claw row", "after the claw row"])
def test_points_already_spent_reach_the_tasks_board(client, shop, door, tasks, monkeypatch, when):
    """Round 11 (ruling of 11-07: a visible exception for anything unresolved).
    Before, points the customer had spent were only an ERROR log: before the claw
    row the edit closed with nobody told; after it the edit stayed OPEN for good
    with nobody told. Both now put one task on the board, which IMS closes once
    the claw lands; the edit's own states are unchanged."""
    from api.routers import loyalty

    oid = door.arm(_saved_bill(client, shop, [_line(SVC)]))
    reason = "balance_underflow" if when == "before the claw row" else "claw_move_underflow"
    answer = {"r": {"ok": False, "reason": reason, "delta": 10}}
    monkeypatch.setattr(loyalty, "regate_earn_after_edit", lambda doc, user_id=None: answer["r"])
    lines = [_as_sent(ln, discount_percent=10) for ln in _order(shop, oid)["items"]]
    assert door.press(oid, lines).status_code == 200
    ref = {"source_ref": f"order_points_unclawed:{oid}"}
    assert _op_states(shop, oid) == (["SETTLED"] if reason == "balance_underflow" else ["OPEN"])
    _sweep(shop)
    rows = list(tasks.find(ref))
    assert len(rows) == 1 and rows[0]["status"] == "OPEN", rows
    assert "10 loyalty points" in rows[0]["title"] and rows[0]["store_id"] == STORE
    answer["r"] = {"ok": True, "clawed": 10}
    if reason == "balance_underflow":  # a person's call: a later edit may take them
        assert door.press(oid, [_as_sent(ln, discount_percent=20)
                                for ln in _order(shop, oid)["items"]]).status_code == 200
    else:
        _sweep(shop)
    assert tasks.find_one(ref)["status"] == "COMPLETED"
    assert set(_op_states(shop, oid)) == {"SETTLED"}


_SPENT = {"ok": False, "reason": "balance_underflow", "delta": 10}
TASK_FAULTS = ["the insert fails", "the store is unreachable", "the read fails"]


@contextmanager
def _tasks_fault(monkeypatch, tasks, fault):
    """One way the Tasks store can fail the points task. Every other collection
    stays healthy, as in Codex's native probe (an AutoReconnect at tasks.insert_one)."""
    from api import dependencies as dm

    kind = type(tasks)
    real_insert, real_find = kind.insert_one, kind.find

    def insert(self, doc, *a, **k):
        if self.name == "tasks":
            if fault == "the reply is lost":
                real_insert(self, doc, *a, **k)
            raise ConnectionError("AUDIT task persistence failure")
        return real_insert(self, doc, *a, **k)

    def find(self, *a, **k):
        if self.name == "tasks":
            raise ConnectionError("AUDIT task read failure")
        return real_find(self, *a, **k)

    with monkeypatch.context() as m:
        if fault in ("the insert fails", "the reply is lost"):
            m.setattr(kind, "insert_one", insert)
        elif fault == "the read fails":
            m.setattr(kind, "find", find)
        else:
            m.setattr(dm, "get_task_repository", lambda: None)
        yield


def _spent_points_edit(client, shop, door, monkeypatch):
    """A bill whose edit lowers its earn after the customer spent the points."""
    from api.routers import loyalty

    oid = door.arm(_saved_bill(client, shop, [_line(SVC)]))
    monkeypatch.setattr(loyalty, "regate_earn_after_edit", lambda doc, user_id=None: dict(_SPENT))
    lines = [_as_sent(ln, discount_percent=10) for ln in _order(shop, oid)["items"]]
    return oid, lines, {"source_ref": f"order_points_unclawed:{oid}"}


TASK_RECOVERIES = ["the sweep", "an identical retry", "a different edit"]


@pytest.mark.parametrize("recovery", TASK_RECOVERIES)
@pytest.mark.parametrize("fault", TASK_FAULTS)
def test_a_points_task_that_could_not_be_raised_stays_owed(client, shop, door, tasks, monkeypatch, fault, recovery):
    """Codex round 8 R8-A (D81 handoff), both edit doors. The head-office task's
    insert failed; the edit answered 200 and closed SETTLED, two healthy sweeps
    raised nothing, and the revised invoice's identical replay raised nothing
    either. The edit now stays OPEN while its task is owed, and the sweep or the
    next press of either door (a replay or a different edit) raises it, once."""
    oid, lines, ref = _spent_points_edit(client, shop, door, monkeypatch)
    with _tasks_fault(monkeypatch, tasks, fault):
        assert door.press(oid, lines).status_code == 200
    assert tasks.count_documents(ref) == 0
    assert _op_states(shop, oid) == ["OPEN"], "an edit whose task is owed is not settled"

    def recover():
        if recovery == "the sweep":
            _sweep(shop)
        elif recovery == "an identical retry":
            assert door.press(oid, lines).status_code == 200
        else:
            again = [_as_sent(ln, discount_percent=20) for ln in _order(shop, oid)["items"]]
            assert door.press(oid, again).status_code == 200

    recover()
    rows = list(tasks.find(ref))
    assert len(rows) == 1 and rows[0]["status"] == "OPEN" and "10 loyalty points" in rows[0]["title"], rows
    assert set(_op_states(shop, oid)) == {"SETTLED"}
    recover()
    _sweep(shop)
    assert tasks.count_documents(ref) == 1, "raised once"


def test_a_points_task_whose_insert_reply_was_lost_is_the_task(client, shop, door, tasks, monkeypatch):
    """R8-A, the other half: the insert landed and its reply was lost. The task
    read back off the board is the handoff: the edit settles, and no retry or
    sweep raises a second one."""
    oid, lines, ref = _spent_points_edit(client, shop, door, monkeypatch)
    with _tasks_fault(monkeypatch, tasks, "the reply is lost"):
        assert door.press(oid, lines).status_code == 200
    assert tasks.count_documents(ref) == 1 and _op_states(shop, oid) == ["SETTLED"]
    assert door.press(oid, lines).status_code == 200
    _sweep(shop)
    assert tasks.count_documents(ref) == 1


def test_a_points_task_ims_could_not_close_stays_owed(client, shop, door, tasks, monkeypatch):
    """R8-A, the closing side: the claw landed but the task could not be closed.
    The edit stays OPEN and the sweep closes the task; before, it stayed on the
    board for good, saying points were not taken back that had been."""
    from api.routers import loyalty

    oid, lines, ref = _spent_points_edit(client, shop, door, monkeypatch)
    assert door.press(oid, lines).status_code == 200
    assert tasks.find_one(ref)["status"] == "OPEN"
    monkeypatch.setattr(loyalty, "regate_earn_after_edit", lambda doc, user_id=None: {"ok": True, "clawed": 10})
    kind = type(tasks)
    real = kind.update_many

    def refused(self, *a, **k):
        if self.name == "tasks":
            raise ConnectionError("AUDIT task close failure")
        return real(self, *a, **k)

    with monkeypatch.context() as m:
        m.setattr(kind, "update_many", refused)
        assert door.press(oid, [_as_sent(ln, discount_percent=20)
                                for ln in _order(shop, oid)["items"]]).status_code == 200
    assert tasks.find_one(ref)["status"] == "OPEN" and "OPEN" in _op_states(shop, oid)
    _sweep(shop)
    assert tasks.find_one(ref)["status"] == "COMPLETED"
    assert set(_op_states(shop, oid)) == {"SETTLED"}


def test_the_sweep_reaches_every_open_edit_row_in_turn(shop, monkeypatch):
    """Round 11: the sweep reads 200 OPEN rows a tick, unsorted. Rows that stay
    OPEN for long (owed points) filled every tick and a newer stuck row was never
    read. Rows are now read least recently tried first."""
    from api.routers.orders import edit_ops

    old = utc_now_naive() - timedelta(hours=2)
    coll = shop["db"].get_collection("order_edit_ops")
    coll.insert_many([{"op_id": f"op-{n:03d}", "order_id": f"gone-{n:03d}", "state": "OPEN",
                       "created_at": old + timedelta(seconds=n)} for n in range(201)])
    first = asyncio.run(edit_ops.sweep_edit_ops())
    assert first["unfinished"] == 200
    late = coll.find_one({"tried_at": None}, {"_id": 0, "op_id": 1})
    assert late is not None, "200 of 201 tried"
    asyncio.run(edit_ops.sweep_edit_ops())
    assert coll.count_documents({"tried_at": None}) == 0, "the row left out is read on the next tick"


def test_a_lens_given_back_before_its_cell_existed_is_swept_back(client, shop, cells, monkeypatch):
    """D77, no window: the press stalls before its reserve, the sweep gives the op
    back while the lens's cell does not exist yet (nothing to void), the cell is
    then created (stock received) and the stalled press reserves on it and dies.
    Before, the reservation stayed held for a bill that never carries it and the
    GIVEN_BACK op was never looked at again. The give-back now remembers that it
    fenced nothing, and the sweep re-runs it (whatever its age) until the cell
    carries the void or the reservation went back."""
    from api.routers.orders import admin_edit, edit_ops

    oid = _saved_bill(client, shop, [_line(SVC)])
    before = _order(shop, oid)
    lines = [_as_sent(before["items"][0]), _lens()]
    quiet = type(client)(client.app, raise_server_exceptions=False)
    real_sweep = edit_ops.sweep_edit_ops

    async def sweep_then_receive():
        out = await real_sweep()
        cells(on_hand=5)  # the cell is created after the give-back
        return out

    async def died(op):
        return False

    with monkeypatch.context() as m:
        m.setattr(edit_ops, "sweep_edit_ops", sweep_then_receive)
        seen = _stall_take_past_the_sweep(shop, m, oid, "before the take")
        m.setattr(admin_edit, "give_back", died)
        r = quiet.put(f"/api/v1/orders/{oid}/superadmin-edit",
                      json={"reason": "correcting this bill", "items": lines}, headers=_token(ADMIN))
    assert seen and seen[0]["given_back"] == 1 and r.status_code == 409, (seen, r.text)
    assert cells.read() == (5, 1), "the late reserve landed on the new cell"
    shop["db"].get_collection("order_edit_ops").update_many(
        {"order_id": oid}, {"$set": {"created_at": utc_now_naive() - timedelta(days=30)}})
    asyncio.run(edit_ops.sweep_edit_ops())
    assert cells.read() == (5, 0), "the stranded reservation went back"
    asyncio.run(edit_ops.sweep_edit_ops())
    assert cells.read() == (5, 0), "a repeat moves nothing"
    assert _op_states(shop, oid) == ["GIVEN_BACK"] and _order(shop, oid)["items"] == before["items"]
    assert not shop["db"].get_collection("order_edit_ops").find_one({"order_id": oid}).get("lens_unfenced")


def test_a_row_naming_no_sale_never_frees_a_unit_unfenced(client, shop, door, monkeypatch):
    """D77: an edit row that names its removed units but not which sale of each
    (a row written before marks existed) used to release them by stock id alone
    (ANY_SALE), the unfenced release Codex r7 P1 reproduced. Such a row now
    frees nothing: the unit stays SOLD and the bill is flagged for a person."""
    from api.routers.orders import edit_ops

    oid = door.arm(_saved_bill(client, shop, [_line(FR, stock_id="SU-FR-A"), _line(SVC)]))
    svc = _as_sent(next(ln for ln in _order(shop, oid)["items"] if ln["product_id"] == SVC))
    real = edit_ops._name_units

    def unmarked(order, entries, new_items):
        real(order, entries, new_items)
        for entry in entries:
            entry.pop("marks", None)

    monkeypatch.setattr(edit_ops, "_name_units", unmarked)
    assert door.press(oid, [svc]).status_code == 200
    assert _sold_to(shop, oid) == ["SU-FR-A"], "freed by stock id alone"
    assert _order(shop, oid)[FLAG] is True


# ---------------------------------------------------------------------------
# Verifier round of 4f8a5095 (2026-11-30), D81: the points task is decided on
# the bill as it stands now, for the customer the task is about.
# ---------------------------------------------------------------------------

POINTS_REF = "order_points_unclawed:"


@pytest.fixture
def points(shop, tasks, monkeypatch):
    """The real loyalty repositories on this shop's database: a bill that earned
    `pts` for `customer`, whose account then holds `balance`."""
    from api.routers import loyalty
    from database.repositories.loyalty_repository import (
        LoyaltyAccountRepository,
        LoyaltyTransactionRepository,
    )

    accounts = LoyaltyAccountRepository(shop["db"].get_collection("loyalty_accounts"))
    txns = LoyaltyTransactionRepository(shop["db"].get_collection("loyalty_transactions"))
    monkeypatch.setattr(loyalty, "get_loyalty_account_repository", lambda: accounts)
    monkeypatch.setattr(loyalty, "get_loyalty_transaction_repository", lambda: txns)

    class Points:
        repo = accounts

        @staticmethod
        def earned(oid, customer="cust-psi", spare=0):
            """What the bill earned at the till (10 if it earned nothing there);
            the account then holds that much less what was spent, plus `spare`
            (0: every point already spent)."""
            accounts.find_or_create(customer)
            if not txns.collection.find_one({"order_id": oid, "type": "EARN"}):
                txns.claim_earn_for_order(customer, oid, {
                    "txn_id": f"earn-{oid}", "customer_id": customer, "type": "EARN", "points": 10,
                    "order_id": oid, "tier_at_earn": "BRONZE", "created_at": utc_now_naive()})
            pts = sum(int(t["points"]) for t in txns.collection.find({"order_id": oid, "type": "EARN"}))
            accounts.collection.update_one({"customer_id": customer}, {"$set": {"balance_points": spare}})
            return pts

        @staticmethod
        def account(customer="cust-psi"):
            return accounts.find_by_id(customer)

        @staticmethod
        def claws(oid):
            return list(txns.collection.find({"edit_regate_of_order_id": oid}, {"_id": 0}))

        @staticmethod
        def board(oid):
            return list(tasks.find({"source_ref": POINTS_REF + oid}, {"_id": 0}))

    return Points


def _discounted(shop, oid, pct=10):
    return [_as_sent(ln, discount_percent=pct) for ln in _order(shop, oid)["items"]]


@pytest.mark.parametrize("when", ["before the claw row", "after the claw row"])
def test_a_bill_moved_to_another_customer_keeps_the_first_customers_points_task(
        client, shop, door, points, other_customer, monkeypatch, when):
    """Must-fix 1 of the 4f8a5095 review. Edit 1 lowers what the bill earns after
    its customer spent the points: a head-office task. Edit 2 only corrects the
    bill's customer. Before, the re-gate ran for the NEW customer (no rows: ok),
    so IMS closed the task as 'system' saying it took the points back: a claw
    row recorded and never moved stayed unmoved for good, and an Admin-only
    task (D81) was waived by IMS. Now the recorded claw is finished for the
    customer it was recorded against, and a task about another customer stays
    for head office."""
    from database.repositories.loyalty_repository import LoyaltyTransactionRepository

    oid = door.arm(_saved_bill(client, shop, [_line(FR)]))
    pts = points.earned(oid)
    if when == "after the claw row":  # the balance covers the claw when it is checked
        points.repo.collection.update_one({"customer_id": "cust-psi"}, {"$set": {"balance_points": pts}})
    real = LoyaltyTransactionRepository.create

    def spent_between(self, data, *a, **k):  # a redeem lands between the claw row and its move
        out = real(self, data, *a, **k)
        if data.get("edit_regate_of_order_id") == oid:
            points.repo.collection.update_one({"customer_id": "cust-psi"}, {"$set": {"balance_points": 0}})
        return out

    with monkeypatch.context() as m:
        m.setattr(LoyaltyTransactionRepository, "create", spent_between)
        assert door.press(oid, _discounted(shop, oid)).status_code == 200
    [task] = points.board(oid)
    assert task["status"] == "OPEN" and task["payload"]["customer_id"] == "cust-psi", task
    assert task["payload"]["owed"] is (when == "after the claw row")

    r = _edit(client, oid, _discounted(shop, oid), route=door.name, customer_id=other_customer,
              **DOORS[door.name])
    assert r.status_code == 200, r.text
    _sweep(shop)
    [task] = points.board(oid)
    assert task["status"] == "OPEN", "IMS closed a task about the customer the bill moved off"
    if when == "before the claw row":
        assert points.claws(oid) == [] and set(_op_states(shop, oid)) == {"SETTLED"}
        return
    [claw] = points.claws(oid)
    assert claw["customer_id"] == "cust-psi"
    assert claw["txn_id"] not in (points.account().get("applied_reversals") or [])
    assert "OPEN" in _op_states(shop, oid), "a recorded claw not yet moved is still owed"
    # The first customer's balance covers it again: the claw moves, once, and
    # IMS closes the task saying so.
    points.repo.collection.update_one({"customer_id": "cust-psi"}, {"$set": {"balance_points": pts + 5}})
    _sweep(shop)
    _sweep(shop)
    acct = points.account()
    assert acct["balance_points"] == 5 and claw["txn_id"] in acct["applied_reversals"]
    [task] = points.board(oid)
    assert task["status"] == "COMPLETED" and "took back" in task["completion_notes"], task
    assert set(_op_states(shop, oid)) == {"SETTLED"}


def _race(client, shop, door, monkeypatch, oid, where, first, second, **first_body):
    """Press 1 (`first`) lands and stalls in its settle, `where`; press 2
    (`second`, its own client and event loop) runs to its answer inside that
    stall. Returns both answers."""
    from concurrent.futures import ThreadPoolExecutor

    from api.routers import loyalty
    from api.routers.orders import edit_ops

    started, answers = [], []
    other = type(client)(client.app)  # its own event loop: press 1's is stalled

    def press_two():
        started.append(True)
        with ThreadPoolExecutor(1) as pool:
            answers.append(pool.submit(lambda: _edit(
                other, oid, second(), route=door.name, **DOORS[door.name])).result())

    if where == "before the bill is read":
        real = edit_ops._commit_departed_lenses

        async def stalled(op, failed):
            if op["order_id"] == oid and not started:
                press_two()
            return await real(op, failed)

        monkeypatch.setattr(edit_ops, "_commit_departed_lenses", stalled)
    else:
        real = loyalty.regate_earn_after_edit

        def stalled(doc, user_id=None):
            if doc.get("order_id") == oid and not started:
                press_two()
            return real(doc, user_id=user_id)

        monkeypatch.setattr(loyalty, "regate_earn_after_edit", stalled)
    r = _edit(client, oid, first, route=door.name, **first_body, **DOORS[door.name])
    return r, answers[0] if answers else None


def _whole_board(points, oid):
    """Every row the bill's points task ever had, closed ones included."""
    return [(t["status"], t.get("completed_by"), (t.get("payload") or {}).get("points"))
            for t in points.board(oid)]


@pytest.mark.parametrize("where", ["before the bill is read", "after the bill is read"])
def test_a_slower_earlier_edit_never_closes_the_task_a_later_edit_raised(
        client, shop, door, points, monkeypatch, where):
    """Must-fixes 2 and 3 of the 4f8a5095 review, and the verifier's V1 of
    c89f4888. Press 1 (a name correction) lands and stalls in its settle;
    press 2 raises the discount, so the bill no longer earns the point the
    customer spent, and puts the task up. Press 1 then re-gated its copy of the
    bill (still earning): ok, and it closed press 2's task as 'system' saying a
    later edit meant nothing was owed -- an Admin-only task (D81) closed by IMS
    with a false note, the board empty until the sweep. Now a press whose bill
    moved after it read it writes nothing to the task: it stays OPEN and the
    next runner decides on the bill as it stands. The WHOLE board is read, closed
    rows included, before and after the sweep."""
    oid = door.arm(_saved_bill(client, shop, [_line(FR)]))
    pts = points.earned(oid)
    r, two = _race(client, shop, door, monkeypatch, oid, where,
                   [_as_sent(ln) for ln in _order(shop, oid)["items"]],
                   lambda: _discounted(shop, oid), customer_name="Asha K")
    assert r.status_code == 200, r.text
    assert two is not None and two.status_code == 200, two and two.text
    assert _whole_board(points, oid) == [("OPEN", None, pts)], points.board(oid)
    _sweep(shop)
    assert _whole_board(points, oid) == [("OPEN", None, pts)], points.board(oid)
    assert points.board(oid)[0]["payload"]["owed"] is False
    assert set(_op_states(shop, oid)) == {"SETTLED"}
    assert points.account()["balance_points"] == 0 and points.claws(oid) == []


def test_a_stale_smaller_figure_never_rewrites_a_later_larger_one(client, shop, door, points, monkeypatch):
    """The sibling of V1 (verifier, c89f4888). Press 1 discounts one frame of
    two and stalls after reading the bill; press 2 discounts both, so the task
    says the larger figure. Press 1's stale 'not ok' answer (the smaller
    figure) rewrote the task down: head office was told fewer points were owed
    than were. Now it writes nothing; the next runner, on the bill as it
    stands, keeps the larger figure."""
    oid = door.arm(_saved_bill(client, shop, [_line(FR, stock_id="SU-FR-A"), _line(FR, stock_id="SU-FR-B")]))
    pts = points.earned(oid)
    items = _order(shop, oid)["items"]
    r, two = _race(client, shop, door, monkeypatch, oid, "after the bill is read",
                   [_as_sent(items[0], discount_percent=10), _as_sent(items[1])],
                   lambda: _discounted(shop, oid))
    assert r.status_code == 200, r.text
    assert two is not None and two.status_code == 200, two and two.text
    assert _whole_board(points, oid) == [("OPEN", None, pts)], points.board(oid)
    _sweep(shop)
    assert _whole_board(points, oid) == [("OPEN", None, pts)], points.board(oid)
    assert set(_op_states(shop, oid)) == {"SETTLED"}
    assert points.account()["balance_points"] == 0 and points.claws(oid) == []
