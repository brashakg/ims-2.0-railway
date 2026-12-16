"""DEC05-MONEY-01: pieces REJECTED at receiving never enter the purchased-cost pool.

A receipt's rejected pieces sit in QUARANTINED with receipt_disposition
REJECTED: the supplier's goods in our custody, on their way back, never
bought. product_cost._held counted them by status alone, so an accepted-only
bill took them for its own still-held pieces: 10 delivered / 8 accepted / 2
rejected, one accepted piece sold at its frozen 500, a 4200 bill for the 8
(500 + 5% GST it cannot claim = 525) stored 522.22 (basis 1, held 8) and lost
the sold piece's +25 true-up. An ACCEPTED piece quarantined later is still
ours and stays in the pool (a blanket QUARANTINED exclusion fails here).
"""

import copy
from datetime import timedelta

import pytest

from api.routers import purchase_invoices as pi
from api.services import product_cost
from api.utils.event_time import utc_now
from tests.test_one_average_cost_s4 import _avg, _db, _no_finish, _pieces, _restore_router  # noqa: F401


def _receipt(db, gid, accepted, rejected):
    db.grns.insert_one({"grn_id": gid, "status": "PARTIALLY_ACCEPTED" if rejected else "ACCEPTED",
                        "vendor_id": "V", "store_id": "S1",
                        "items": [{"product_id": "P", "accepted_qty": accepted, "rejected_qty": rejected}]})
    for i in range(rejected):  # as grn_rejections mints them
        db.stock_units.insert_one({"stock_id": f"GRN-REJ-{gid}{i}", "product_id": "P", "store_id": "S1",
                                   "status": "QUARANTINED", "quantity": 1, "grn_id": gid,
                                   "receipt_disposition": "REJECTED", "rtv_vendor_id": f"VR-{gid}"})


def _sold(db, gid, cost=500.0):
    db.stock_units.insert_one({"stock_id": f"S{gid}", "product_id": "P", "store_id": "S1", "status": "SOLD",
                               "quantity": 1, "grn_id": gid, "order_id": f"O{gid}",
                               "sold_at": "2026-12-04T10:00:00"})
    db.orders.insert_one({"order_id": f"O{gid}",
                          "items": [{"product_id": "P", "quantity": 1, "cost_at_sale": cost, "category": "FRAME"}]})


def _bill(gid, qty):
    """The accepted-only bill: qty x 500 + 5% GST it cannot claim (4200 for 8)."""
    return {"bill_id": f"B{gid}", "invoice_id": f"B{gid}", "invoice_number": f"N-{gid}", "status": "OUTSTANDING",
            "grn_id": gid, "store_id": "S1", "cost_state": product_cost.PENDING, "itc_eligible": False,
            "bill_date": "2026-12-05", "created_by": "acc",
            "created_at": (utc_now() - timedelta(minutes=10)).isoformat(),
            "lines": [{"product_id": "P", "qty": qty, "unit_price": 500.0, "taxable": qty * 500.0,
                       "gst_rate": 5, "cgst": qty * 12.5, "sgst": qty * 12.5}]}


def _accept(db, bill):
    db.vendor_bills.insert_one(copy.deepcopy(bill))
    pi._apply_accepted_bill(db, bill, actor="acc")


def _row(db, key):
    (row,) = [r for r in db.products.find_one({"product_id": "P"})["cost_history"] if r["key"] == key]
    return row


def _retry_and_sweep(db, bill):
    """Identical re-apply, a lost acknowledgement (cost in, bill left PENDING,
    its variance row lost) and two recovery sweeps."""
    pi._apply_accepted_bill(db, bill, actor="acc")
    db.cogs_variances.delete_many({})
    db.vendor_bills.update_one({"bill_id": bill["bill_id"]}, {"$set": {"cost_state": product_cost.PENDING}})
    assert pi.finish_accepted_bills(db) == 1
    assert pi.finish_accepted_bills(db) == 0
    assert db.vendor_bills.find_one({"bill_id": bill["bill_id"]})["cost_state"] == product_cost.APPLIED


@pytest.mark.parametrize("accepted, rejected", [(8, 2), (2, 1), (8, 0), (2, 0)])
def test_rejected_pieces_take_no_cost_and_the_sold_piece_is_trued_up_once(accepted, rejected):
    db = _db(500.0)
    _receipt(db, "G", accepted, rejected)
    _pieces(db, accepted - 1, "G")
    _sold(db, "G")
    bill = _bill("G", accepted)
    _accept(db, bill)
    for _ in range(2):
        assert _avg(db) == 525.0
        row = _row(db, "BG")
        assert (row["qty"], row["held"], row["basis"]) == (float(accepted), float(accepted - 1), 0.0)
        assert row["claimed"] == ["SG"]
        (var,) = db.cogs_variances.find({}, {"_id": 0})
        assert (var["pieces"], var["amount"], var["stock_ids"], var["store_id"]) == (1, 25.0, ["SG"], "S1")
        assert [ln["store_id"] for ln in var["lines"]] == ["S1"]
        assert len(db.products.find_one({})["cost_history"]) == 1
        assert product_cost.variance_by(db) == {None: 25.0}
        _retry_and_sweep(db, bill)
    # The rejected pieces stay the supplier's: untouched, out of the pool.
    rej = list(db.stock_units.find({"receipt_disposition": "REJECTED"}))
    assert len(rej) == rejected and all(u["status"] == "QUARANTINED" and "cost_price" not in u for u in rej)
    assert product_cost.basis_pieces(db, "P", db.products.find_one({})["cost_keys"]) == accepted - 1


def test_an_accepted_piece_quarantined_later_stays_in_the_pool():
    """Two older costed pieces at 400 (one quarantined since: still ours).
    Receipt G: 10 delivered, 8 accepted / 2 rejected; of the 8, 6 on the
    shelf, 1 quarantined later (ours), 1 sold at its frozen 400. Its bill (8
    at 525) averages in the 7 we hold: (2 x 400 + 7 x 525) / 9 = 497.22, and
    trues the sold piece up by 125. Counting the rejected pieces gives 490.91
    with no variance; dropping every quarantined piece gives basis 1, held 6."""
    db = _db(400.0)
    _pieces(db, 1)
    _pieces(db, 1, status="QUARANTINED")
    _receipt(db, "G", 8, 2)
    _pieces(db, 6, "G")
    _pieces(db, 1, "G", status="QUARANTINED", prefix="Q")
    _sold(db, "G", cost=400.0)
    bill = _bill("G", 8)
    _accept(db, bill)
    for _ in range(2):
        assert _avg(db) == 497.22
        row = _row(db, "BG")
        assert (row["basis"], row["held"]) == (2.0, 7.0)
        (var,) = db.cogs_variances.find({})
        assert (var["pieces"], var["amount"], var["stock_ids"]) == (1, 125.0, ["SG"])
        _retry_and_sweep(db, bill)


def test_mixed_receipts_each_bill_prices_only_its_accepted_pieces():
    """Two receipts of P, each with rejections: G1 (4 accepted / 1 rejected,
    one sold) billed first, then G2 (3 accepted / 2 rejected, none sold).
    G1: 3 held at 525 (provisional replaced) + 25 true-up. G2 at 630
    (600 + 5%): (3 x 525 + 3 x 630) / 6 = 577.50. No rejected piece ever
    in the basis."""
    db = _db(500.0, cost_source="PO_RATE")
    _receipt(db, "G1", 4, 1)
    _pieces(db, 3, "G1")
    _sold(db, "G1")
    _receipt(db, "G2", 3, 2)
    _pieces(db, 3, "G2", prefix="V")
    _accept(db, _bill("G1", 4))
    assert _avg(db) == 525.0 and _row(db, "BG1")["held"] == 3.0
    b2 = _bill("G2", 3)
    b2["lines"][0].update(unit_price=600.0, taxable=1800.0, cgst=45.0, sgst=45.0)
    _accept(db, b2)
    assert _avg(db) == 577.5
    assert (_row(db, "BG2")["basis"], _row(db, "BG2")["held"]) == (3.0, 3.0)
    assert [v["amount"] for v in db.cogs_variances.find({})] == [25.0]
