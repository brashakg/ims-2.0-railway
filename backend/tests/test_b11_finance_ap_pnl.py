"""Batch b11 (PR #1423): what reaches the P&L, the bank matcher and the
supplier-credit reference.

  L3-03  An approved expense stays a cost after it is sent to the accountant
         and entered (utils/expense_status, one rule for every reader).
  L3-04  A supplier SERVICES bill (e.g. REPAIRS) is a P&L cost when booked.
  RUN-04 A COMPLETED customer return comes off the P&L in the return's own
         period: its taxable value and GST off sales, and the cost of a GOOD
         piece back on sale off the cost of goods.
  L3-22  The bank matcher matches the money an order actually received (the
         payment leg's amount and day), BSON-dated orders included.
  L3-27  Supplier credits get a consecutive reference; a retried request
         answers the credit it already recorded.

mongomock here; the same five were reproduced and re-verified against a real
local Mongo through the real ASGI app (PR #1423 handover).
No emoji (Windows cp1252).
"""
from __future__ import annotations

import asyncio
import io
import os
import pathlib
import re
import sys
import uuid
from datetime import datetime, timezone

os.environ.setdefault("JWT_SECRET_KEY", "test-secret-key-for-unit-tests")
os.environ.setdefault("ENVIRONMENT", "test")
os.environ.setdefault("MONGODB_URI", "")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mongomock  # noqa: E402
import pytest  # noqa: E402

from api.routers.finance import bank_statement as bank  # noqa: E402
from api.routers.finance import pnl as pnl_mod  # noqa: E402
from api.routers.finance import pnl_breakdown as pb  # noqa: E402
from api.utils.expense_status import COMMITTED_EXPENSE_STATUSES, is_committed_expense  # noqa: E402

SU = {"user_id": "su", "roles": ["SUPERADMIN"], "store_ids": ["S1", "S2"], "active_store_id": "S1"}
RANGE = {"from_date": "2026-11-01", "to_date": "2026-11-30"}


@pytest.fixture
def db(monkeypatch):
    d = mongomock.MongoClient()[f"b11_{uuid.uuid4().hex[:8]}"]
    for mod in (pnl_mod, pb):
        monkeypatch.setattr(mod, "_get_db", lambda: d)
    monkeypatch.setattr(pnl_mod, "_payroll_cost", lambda *_a, **_k: 0.0)
    monkeypatch.setattr(pnl_mod.je_service, "pnl_adjustments", lambda *_a, **_k: {})
    monkeypatch.setattr(pb, "_store_maps", lambda _db: ({"S1": "E1", "S2": "E1"}, {}))
    monkeypatch.setattr(pb, "_payroll_by_store", lambda *_a, **_k: {})
    monkeypatch.setattr(pb, "_store_name_map", lambda _db: {"S1": "Shop 1", "S2": "Shop 2"})
    return d


def _pnl(store_id=None):
    return asyncio.run(pnl_mod.get_pnl(store_id=store_id, current_user=SU, **RANGE))


def _by_store():
    rows = asyncio.run(pb.get_pnl_by_store(entity_id=None, current_user=SU, **RANGE))["stores"]
    return {r["store_id"]: r for r in rows}


# --------------------------------------------------------------------------
# L3-03
# --------------------------------------------------------------------------


def test_l3_03_an_approved_expense_stays_a_cost_through_the_accountant(db):
    for i, status in enumerate(["APPROVED", "SENT_TO_ACCOUNTANT", "ENTERED", "PENDING", "APPROVING", "REJECTED"]):
        db.expenses.insert_one({"expense_id": f"E{i}", "store_id": "S1", "category": "supplies",
                                "amount": 100.0 * (i + 1), "status": status, "expense_date": "2026-11-05"})
    # APPROVED 100 + SENT_TO_ACCOUNTANT 200 + ENTERED 300; never pending/rejected.
    assert _pnl()["total_expenses"] == 600.0
    assert _by_store()["S1"]["expenses"] == 600.0


def test_l3_03_every_reader_uses_the_one_rule():
    assert set(COMMITTED_EXPENSE_STATUSES) >= {"APPROVED", "SENT_TO_ACCOUNTANT", "ENTERED"}
    assert is_committed_expense("entered") and not is_committed_expense("PENDING")
    assert not is_committed_expense("REJECTED") and not is_committed_expense(None)
    # No reader keeps its own (APPROVED / PAID only) copy of the list.
    api = pathlib.Path(__file__).resolve().parents[1] / "api"
    stale = re.compile(r'\[\s*"APPROVED",\s*"PAID",\s*"approved",\s*"paid"\s*\]'
                       r'|\("APPROVED",\s*"PAID",\s*"SENT_TO_ACCOUNTANT",\s*"REIMBURSED"\)'
                       r'|_ACTUAL_EXPENSE_STATUSES = \("APPROVED",\)')
    hits = [str(p) for p in api.rglob("*.py") if stale.search(p.read_text(encoding="utf-8"))]
    assert hits == [], hits


def test_l3_03_the_cash_drawer_still_counts_an_entered_cash_payout():
    from api.routers.finance import cash_drawer_window as cdw

    class _C:
        def find(self, *_a, **_k):
            return [{"amount": 120.0, "payment_mode": "CASH", "status": "ENTERED",
                     "expense_date": "2026-11-05", "category": "supplies"}]

    class _D:
        def get_collection(self, _n):
            return _C()

    total, _skipped = cdw._cash_expenses_for_window(_D(), "S1", "2026-11-05", "2026-11-05")
    assert total == 120.0


# --------------------------------------------------------------------------
# L3-04
# --------------------------------------------------------------------------


def _bill(bill_id, **kw):
    doc = {"bill_id": bill_id, "vendor_id": "V", "store_id": "S1", "bill_date": "2026-11-04",
           "bill_kind": "SERVICES", "expense_type": "REPAIRS", "taxable_amount": 1000.0,
           "tax_amount": 0.0, "total_amount": 1000.0, "itc_eligible": False, "status": "PAID"}
    doc.update(kw)
    return doc


def test_l3_04_a_services_bill_is_a_pnl_cost_when_booked(db):
    db.vendor_bills.insert_many([
        _bill("REPAIRS"),  # 1000, paid in full
        # GST that is input credit is not a cost; blocked / unclaimable GST is.
        _bill("RENT", expense_type="RENT", taxable_amount=500.0, tax_amount=90.0, itc_eligible=True,
              status="OUTSTANDING", store_id="S2"),
        _bill("FOOD", expense_type="FOOD", taxable_amount=200.0, tax_amount=10.0, itc_eligible=False,
              itc_blocked=True, status="PARTIAL"),
        # Never a P&L expense: stock, transfer mirrors, other months, drafts.
        _bill("GOODS", bill_kind="GOODS", grn_id="G1"),
        _bill("NOKIND", bill_kind=None),
        _bill("MIRROR", source_transfer_id="T1"),
        _bill("OCT", bill_date="2026-10-31"),
        _bill("DRAFT", status="DRAFT"),
    ])
    pnl = _pnl()
    assert pnl["total_expenses"] == 1000.0 + 500.0 + 210.0
    assert pnl["expenses"]["Supplier bills: Repairs and maintenance"] == 1000.0
    rows = _by_store()
    assert (rows["S1"]["expenses"], rows["S2"]["expenses"]) == (1210.0, 500.0)
    assert _pnl(store_id="S2")["total_expenses"] == 500.0


# --------------------------------------------------------------------------
# RUN-04 (the refund and its GOOD-return cost; the stock write-off is
# owner D162, tested below)
# --------------------------------------------------------------------------


def _sale(db):
    db.orders.insert_one({
        "order_id": "O1", "store_id": "S1", "status": "DELIVERED", "payment_status": "PAID",
        "created_at": datetime(2026, 11, 4, 5, 0), "grand_total": 3000.0, "tax_amount": 142.86,
        "items": [{"item_id": "L1", "product_id": "P1", "quantity": 3, "unit_price": 1000.0,
                   "item_total": 3000.0, "taxable_value": 2857.14, "gst_rate": 5.0, "cost_at_sale": 500.0}],
    })


def _ret(rid, created_at, condition="GOOD", restock=True, status="COMPLETED", applied=True):
    # A restock that put a GOOD piece back names its unit (returns.
    # _restock_good_items: every reactivated or minted unit).
    landed = [f"U-{rid}"] if applied and restock and condition == "GOOD" else []
    return {"return_id": rid, "order_id": "O1", "store_id": "S1", "status": status,
            "created_at": created_at, "restock_applied": applied, "restock_stock_ids": landed,
            "items": [{"order_item_id": "L1", "product_id": "P1", "return_qty": 1.0,
                       "condition": condition, "restock": restock}],
            "gst_breakup": {"gross": 1000.0, "taxable": 952.38, "tax": 47.62}}


def test_run_04_a_completed_good_return_comes_off_sales_tax_and_cost(db):
    _sale(db)
    before = _pnl()
    assert (before["revenue"], before["cogs"]) == (2857.14, 1500.0)
    db.returns.insert_one(_ret("R1", "2026-11-04T06:00:00+00:00"))
    after = _pnl()
    assert after["returns_taxable"] == 952.38 and after["returns_tax"] == 47.62
    assert after["revenue"] == 1904.76
    assert after["tax_collected"] == round(142.86 - 47.62, 2)
    assert after["gross_sales_incl_gst"] == 2000.0
    assert after["cogs"] == 1000.0 and after["returns_cogs_reversal"] == 500.0
    # Return-only overstatement was 952.38 - 500 = 452.38.
    assert round(before["gross_profit"] - after["gross_profit"], 2) == 452.38
    row = _by_store()["S1"]
    assert (row["revenue"], row["cogs"]) == (1904.76, 1000.0)


def test_run_04_dated_by_the_return_and_only_good_restocked_pieces_give_cost_back(db):
    _sale(db)
    db.returns.insert_many([
        _ret("DAMAGED", datetime(2026, 11, 5, 5, 0), condition="DAMAGED"),  # BSON date
        _ret("NOT-BACK", "2026-11-06T05:00:00+00:00", restock=False),
        _ret("PENDING", "2026-11-06T05:00:00+00:00", status="PENDING"),
        _ret("DECEMBER", "2026-12-02T05:00:00+00:00"),  # a later period's return
        {**_ret("ADVANCE", "2026-11-06T05:00:00+00:00"), "items": [],
         "gst_breakup": {"taxable": 0.0, "tax": 0.0}},  # advance refund: never revenue
    ])
    pnl = _pnl()
    # Two completed credit notes in November (DAMAGED, NOT-BACK); no cost back.
    assert pnl["returns_taxable"] == round(2 * 952.38, 2)
    assert pnl["returns_cogs_reversal"] == 0.0 and pnl["cogs"] == 1500.0
    # The cost lines stay cost-only: a store manager sees no reversal figure.
    mgr = {"user_id": "m", "roles": ["STORE_MANAGER"], "store_ids": ["S1"], "active_store_id": "S1"}
    masked = asyncio.run(pnl_mod.get_pnl(store_id="S1", current_user=mgr, **RANGE))
    assert "returns_cogs_reversal" not in masked and "cogs" not in masked


# --------------------------------------------------------------------------
# RUN-04 / F-1423-F, owner D162 (2026-12-05): written-off stock is a separate
# 'Stock loss / shrinkage' line INSIDE cost of goods, at cost, on the unit's
# store and the approval day (IST).
# --------------------------------------------------------------------------


def _shrink(store, value, recorded_at, written_off_at=None, **extra):
    row = {"shrinkage_id": uuid.uuid4().hex, "store_id": store, "shrinkage_value": value,
           "recorded_at": recorded_at, **extra}
    if written_off_at:
        row["written_off_at"] = written_off_at
    return row


def test_d162_a_write_off_is_a_stock_loss_line_inside_cogs_on_its_shop_and_day(db):
    _sale(db)
    base = _pnl()
    db.stock_shrinkage.insert_many([
        # a count's write-off on S1, approved 4 Nov
        _shrink("S1", 500.0, "2026-11-04T06:00:00+00:00", count_id="C1"),
        # a piece lost on a transfer, the SENDING shop S2's loss
        _shrink("S2", 300.0, "2026-11-10T06:00:00+00:00", source="TRANSFER_MISSING"),
        # approved 31 Oct 20:00 UTC = 1 Nov 01:30 IST: November
        _shrink("S1", 40.0, "2026-10-31T20:00:00+00:00", count_id="C2"),
        # approved 30 Nov 19:00 UTC = 1 Dec IST: NOT November
        _shrink("S1", 7.0, "2026-11-30T19:00:00+00:00", count_id="C3"),
        # a stuck count finished in December: booked on the approval day
        _shrink("S1", 60.0, "2026-12-03T06:00:00+00:00", "2026-11-20T06:00:00+00:00",
                count_id="C4", recovered=True),
        # finished in November, approved in October: not November
        _shrink("S1", 9.0, "2026-11-02T06:00:00+00:00", "2026-10-30T06:00:00+00:00",
                count_id="C5", recovered=True),
    ])
    pnl = _pnl()
    assert pnl["stock_loss"] == 900.0  # 500 + 300 + 40 + 60
    assert pnl["cogs"] == round(base["cogs"] + 900.0, 2)
    assert round(base["gross_profit"] - pnl["gross_profit"], 2) == 900.0
    assert round(base["net_profit"] - pnl["net_profit"], 2) == 900.0
    # never an expense or a journal: inside cost of goods only
    assert pnl["total_expenses"] == base["total_expenses"]
    assert pnl["je_expense_adjustment"] == base["je_expense_adjustment"]
    s1, s2 = _pnl(store_id="S1"), _pnl(store_id="S2")
    assert (s1["stock_loss"], s2["stock_loss"]) == (600.0, 300.0)
    rows = _by_store()
    assert rows["S1"]["cogs"] == round(base["cogs"] + 600.0, 2)
    assert rows["S2"]["cogs"] == 300.0
    # the category view still adds up to the statement: its own row
    cat = asyncio.run(pb.get_pnl_by_category(store_id=None, entity_id=None, current_user=SU, **RANGE))
    crow = {c["category"]: c for c in cat["categories"]}
    assert crow[pb.STOCK_LOSS_CATEGORY]["cogs"] == 900.0
    assert round(sum(c["cogs"] for c in cat["categories"]), 2) == pnl["cogs"]
    assert cat["total_gross_profit"] == pnl["gross_profit"]
    # a damage write-off undone takes its loss back on the undo day, never an edit
    db.stock_shrinkage.insert_many([
        _shrink("S1", 200.0, "2026-11-05T06:00:00+00:00", "2026-11-05T06:00:00+00:00",
                source="QUARANTINE_DAMAGE"),
        _shrink("S1", -200.0, "2026-12-02T06:00:00+00:00", "2026-12-02T06:00:00+00:00",
                source="QUARANTINE_DAMAGE_UNDONE"),
    ])
    assert _pnl()["stock_loss"] == 1100.0
    dec = asyncio.run(pnl_mod.get_pnl(store_id=None, current_user=SU,
                                      from_date="2026-12-01", to_date="2026-12-31"))
    assert dec["stock_loss"] == -193.0  # the -200 undo and the 7 approved 1 Dec IST
    # cost-only, like every other cost line
    mgr = {"user_id": "m", "roles": ["STORE_MANAGER"], "store_ids": ["S1"], "active_store_id": "S1"}
    masked = asyncio.run(pnl_mod.get_pnl(store_id="S1", current_user=mgr, **RANGE))
    assert "stock_loss" not in masked


# --------------------------------------------------------------------------
# L3-22
# --------------------------------------------------------------------------


def _import(d, amount, monkeypatch):
    from starlette.datastructures import UploadFile

    monkeypatch.setattr(bank, "_get_db", lambda: d)
    csv = f"Date,Description,Debit,Credit,Balance\n2026-11-04,NEFT IN,0,{amount},5000\n"
    out = asyncio.run(bank.import_bank_statement(
        file=UploadFile(filename="s.csv", file=io.BytesIO(csv.encode())),
        store_id="S1", account_name="B", current_user=SU))
    return out["rows"][0]


@pytest.mark.parametrize("created_at", [datetime(2026, 11, 4, 4, 33), "2026-11-04T10:03:26"])
def test_l3_22_bank_credit_matches_the_money_received_not_the_invoice(monkeypatch, created_at):
    d = mongomock.MongoClient()[f"b11_{uuid.uuid4().hex[:8]}"]
    d.orders.insert_one({
        "order_id": "O-PART", "order_number": "ORD-1", "store_id": "S1", "created_at": created_at,
        "grand_total": 1000.0, "amount_paid": 100.0, "payment_status": "PARTIAL",
        "payments": [
            {"payment_id": "PAY-BANK", "method": "BANK_TRANSFER", "amount": 100.0,
             "received_at": "2026-11-04T06:00:00+00:00", "reference": "UTR1"},
            # Cash goes to the drawer, never the bank as this credit.
            {"payment_id": "PAY-CASH", "method": "CASH", "amount": 50.0,
             "received_at": "2026-11-04T06:00:00+00:00"},
        ],
    })
    got = _import(d, 100, monkeypatch)
    assert got["match_type"] == "RECEIPT" and got["match"]["id"] == "PAY-BANK"
    assert got["match"]["amount"] == 100.0
    # The Rs 1,000 invoice total was never received: no false match.
    assert _import(d, 1000, monkeypatch)["match_type"] == "UNMATCHED"
    assert _import(d, 50, monkeypatch)["match_type"] == "UNMATCHED"


def test_l3_22_a_leg_dated_outside_the_window_or_another_shops_does_not_match(monkeypatch):
    d = mongomock.MongoClient()[f"b11_{uuid.uuid4().hex[:8]}"]
    d.orders.insert_many([
        {"order_id": "OLD", "store_id": "S1", "created_at": datetime(2026, 11, 4),
         "payments": [{"payment_id": "P-OLD", "method": "UPI", "amount": 100.0,
                       "received_at": datetime(2026, 10, 20, 6, 0)}]},
        {"order_id": "OTHER", "store_id": "S2", "created_at": datetime(2026, 11, 4),
         "payments": [{"payment_id": "P-S2", "method": "UPI", "amount": 100.0,
                       "received_at": datetime(2026, 11, 4, 6, 0)}]},
    ])
    assert _import(d, 100, monkeypatch)["match_type"] == "UNMATCHED"


# --------------------------------------------------------------------------
# L3-27
# --------------------------------------------------------------------------


@pytest.fixture
def ap(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api.routers import vendors as vendors_pkg
    from api.routers.auth import get_current_user
    from database.repositories.vendor_repository import VendorRepository

    d = mongomock.MongoClient()[f"b11_{uuid.uuid4().hex[:8]}"]
    d.vendors.insert_one({"vendor_id": "V1", "legal_name": "Lens Co", "trade_name": "Lens Co", "is_active": True})
    d.stores.insert_one({"store_id": "S1", "store_code": "BV-S1"})
    monkeypatch.setattr(vendors_pkg, "_get_db", lambda: d)
    monkeypatch.setattr(vendors_pkg, "get_vendor_repository", lambda: VendorRepository(d["vendors"]))
    app = FastAPI()
    app.include_router(vendors_pkg.router, prefix="/vendors")

    async def _admin():
        return {"user_id": "adm", "roles": ["ADMIN"], "store_ids": ["S1"], "active_store_id": "S1"}

    app.dependency_overrides[get_current_user] = _admin
    return d, TestClient(app)


def _credit(cli, request_id=None, amount=10.0):
    body = {"amount": amount, "date": "2026-11-04", "reason": "scheme", "cn_type": "SCHEME_CN", "store_id": "S1"}
    if request_id:
        body["request_id"] = request_id
    return cli.post("/vendors/V1/debit-notes?store_id=S1", json=body)


def test_l3_27_same_minute_supplier_credits_get_distinct_references(ap):
    d, cli = ap
    a, b = _credit(cli), _credit(cli)
    assert a.status_code == b.status_code == 201, (a.text, b.text)
    numbers = [a.json()["debit_note_number"], b.json()["debit_note_number"]]
    assert numbers == ["DN/BV-S1/26-27/0001", "DN/BV-S1/26-27/0002"]


def test_l3_27_a_retried_request_answers_the_credit_it_recorded(ap):
    d, cli = ap
    first = _credit(cli, "req-b11-0001")
    again = _credit(cli, "req-b11-0001")
    assert first.status_code == 201 and again.status_code in (200, 201)
    assert again.json()["debit_note_id"] == first.json()["debit_note_id"]
    assert d.vendor_debit_notes.count_documents({}) == 1
    # The same id with a different amount is a stale form: refused, nothing written.
    changed = _credit(cli, "req-b11-0001", amount=99.0)
    assert changed.status_code == 409
    assert d.vendor_debit_notes.count_documents({}) == 1


# --------------------------------------------------------------------------
# Round 2 (review of a7979233)
# --------------------------------------------------------------------------

MGR = {"user_id": "m", "roles": ["STORE_MANAGER"], "store_ids": ["S1"], "active_store_id": "S1"}
AREA = {"user_id": "a", "roles": ["AREA_MANAGER"], "store_ids": ["S1", "S2"], "active_store_id": "S1"}
ACCT = {"user_id": "c", "roles": ["ACCOUNTANT"], "store_ids": ["S1", "S2"], "active_store_id": "S1"}


def _order(oid, **kw):
    doc = {"order_id": oid, "store_id": "S1", "status": "DELIVERED", "payment_status": "PAID",
           "created_at": datetime(2026, 10, 4, 5, 0), "grand_total": 1000.0, "tax_amount": 47.62,
           "items": [{"item_id": "L1", "product_id": "P1", "quantity": 1, "unit_price": 1000.0,
                      "item_total": 1000.0, "taxable_value": 952.38, "gst_rate": 5.0, "cost_at_sale": 500.0}]}
    doc.update(kw)
    return doc


def test_run_04_a_return_on_an_order_the_books_already_dropped_is_not_reversed_twice(db):
    db.orders.insert_many([
        # Invoiced counter order, advance refunded through the whole-invoice
        # credit note, then cancelled (returns.py _finish_advance_refund).
        _order("ADV", status="CANCELLED", invoice_number="INV-1", advance_refund_status="COMPLETED",
               advance_refund_credit_note="CN-1", created_at=datetime(2026, 11, 3, 5, 0)),
        # The same with the cancel still pending.
        _order("ADV-PENDING", status="CONFIRMED", invoice_number="INV-2", advance_refund_status="COMPLETED",
               advance_refund_credit_note="CN-2", created_at=datetime(2026, 11, 3, 5, 0)),
        # Shopify order imported cancelled + refunded (RET-HIST credit note).
        _order("SHOP-CANCELLED", status="CANCELLED", created_at=datetime(2026, 11, 3, 5, 0)),
        # A pre-IMS historical order: never in the IMS books.
        _order("HIST", status="HISTORICAL"),
    ])
    for oid in ("ADV", "ADV-PENDING", "SHOP-CANCELLED", "HIST", "MISSING-ORDER"):
        db.returns.insert_one({**_ret(f"R-{oid}", "2026-11-06T05:00:00+00:00"), "order_id": oid,
                               "advance_refund": oid.startswith("ADV")})
    pnl = _pnl()
    assert (pnl["returns_taxable"], pnl["returns_tax"], pnl["returns_gross"]) == (0.0, 0.0, 0.0)
    assert (pnl["revenue"], pnl["tax_collected"], pnl["gross_sales_incl_gst"]) == (0, 0, 0)
    assert pnl["cogs"] == 0
    assert _by_store().get("S1", {}).get("revenue", 0) == 0


def test_run_04_a_damaged_piece_put_back_on_sale_gives_its_cost_back_when_released(db):
    db.orders.insert_one(_order("O9"))
    db.returns.insert_one({**_ret("R9", "2026-10-20T05:00:00+00:00", condition="DAMAGED", applied=False),
                           "order_id": "O9", "quarantined_stock_ids": ["U9", "U10"]})
    db.item_events.insert_many([
        # Released to sale in November: the cost comes back then (once).
        {"stock_id": "U9", "event_type": "quarantine.out", "to_state": "AVAILABLE", "product_id": "P1",
         "at": datetime(2026, 11, 8, 5, 0)},
        {"stock_id": "U9", "event_type": "quarantine.out", "to_state": "AVAILABLE", "product_id": "P1",
         "at": datetime(2026, 11, 20, 5, 0)},
        # Written off / sent back to the supplier: stays a cost.
        {"stock_id": "U10", "event_type": "quarantine.out", "to_state": "DAMAGED", "product_id": "P1",
         "at": datetime(2026, 11, 8, 5, 0)},
    ])
    pnl = _pnl()
    assert pnl["returns_taxable"] == 0.0  # the credit note was October's
    assert pnl["returns_cogs_reversal"] == 500.0 and pnl["cogs"] == -500.0
    assert _by_store()["S1"]["cogs"] == -500.0


def _cost_doors(db, monkeypatch, frm="2026-11-01", to="2099-12-31"):
    """Cost of goods for shop S1 on every door that reports it (residual
    p3f2). The statement and its two breakdowns net customer returns; the
    four report doors do not (the sale line keeps its cost), so a returned
    piece written off as damaged must not ALSO carry its loss row there.
    Returns (pnl, by-store, by-category) and (expense-vs-revenue,
    profit-by-store, profit-by-category rows, enterprise-kpis gross profit
    on no sales = minus this month's net stock loss)."""
    from datetime import date

    from api.routers import analytics as an
    from api.routers.reports import customers as rc, growth
    from database.repositories.order_repository import OrderRepository
    from tests.test_cogs_variance_s4 import _Repo

    orepo = OrderRepository(db.orders)
    for mod in (rc, growth):
        monkeypatch.setattr(mod, "get_order_repository", lambda: orepo)
        monkeypatch.setattr(mod, "get_db", lambda: db)
    for name in ("get_order_repository", "get_stock_repository", "get_customer_repository"):
        monkeypatch.setattr(an, name, lambda: _Repo([]))
    monkeypatch.setattr(an, "get_db", lambda: db)
    f, t = date.fromisoformat(frm), date.fromisoformat(to)
    books = (
        _pnl_range(frm, to)["cogs"],
        sum(r["cogs"] for r in asyncio.run(pb.get_pnl_by_store(
            entity_id=None, current_user=SU, from_date=frm, to_date=to))["stores"]),
        sum(c["cogs"] for c in asyncio.run(pb.get_pnl_by_category(
            store_id=None, entity_id=None, current_user=SU, from_date=frm, to_date=to))["categories"]),
    )
    reports = (
        asyncio.run(rc.expense_vs_revenue(store_id="S1", from_date=f, to_date=t, current_user=SU))["cost"],
        {r["store_id"]: r["cost"] for r in asyncio.run(
            growth.profit_by_store(from_date=f, to_date=t, current_user=SU))["data"]},
        {r["category"]: r["cost"] for r in asyncio.run(
            growth.profit_by_category(store_id="S1", from_date=f, to_date=t, current_user=SU))["data"]},
        asyncio.run(an.get_enterprise_kpis(current_user=SU, period="month", store_id="S1"))["margins"]["gross_profit"],
    )
    return books, reports


def test_d162_a_returned_piece_set_aside_then_written_off_is_one_cost_in_cogs(db, monkeypatch):
    """D162 residual (r3:2, rr1-2). A piece the customer returned and the
    return set aside, written off as DAMAGE: its loss row is on the Stock
    loss line on the damage day and its sale cost comes back that same day
    (customer_return_adjustments reads the same row). Control: a piece the
    same way released to sale first gave its cost back at the release, so
    written off later it gives nothing back again. Each piece is in COGS
    exactly once."""
    from api.routers import item_events as ie_router
    from database.repositories.product_repository import StockRepository

    repo = StockRepository(db.stock_units)
    monkeypatch.setattr(ie_router, "_get_db", lambda: db)
    monkeypatch.setattr(ie_router, "get_stock_repository", lambda: repo)
    adm = {"user_id": "adm", "roles": ["ADMIN"], "store_ids": [], "active_store_id": None}
    nov = datetime(2026, 11, 4, 5, 0)
    db.products.insert_one({"product_id": "P1", "cost_price": 500.0})
    for oid, sid in (("O-KEPT", "U-KEPT"), ("O-BACK", "U-BACK")):
        db.orders.insert_one(_order(oid, created_at=nov))
        db.returns.insert_one({**_ret(f"R-{oid}", "2026-11-05T05:00:00+00:00", condition="DAMAGED",
                                      applied=False), "order_id": oid, "quarantined_stock_ids": [sid]})
        db.stock_units.insert_one({"stock_id": sid, "product_id": "P1", "store_id": "S1",
                                   "status": "QUARANTINED", "barcode": f"BC-{sid}", "quantity": 1})
    damage = ie_router.QuarantineReleaseRequest(disposition="DAMAGE")
    # U-BACK goes back on sale (its cost comes back), is quarantined again, damaged.
    asyncio.run(ie_router.quarantine_release("U-BACK", ie_router.QuarantineReleaseRequest(disposition="RESTOCK"), adm))
    asyncio.run(ie_router.quarantine_in("U-BACK", ie_router.QuarantineInRequest(reason="DEFECTIVE"), adm))
    asyncio.run(ie_router.quarantine_release("U-BACK", damage, adm))
    # U-KEPT is written off straight from the return's set-aside.
    asyncio.run(ie_router.quarantine_release("U-KEPT", damage, adm))
    asyncio.run(ie_router.quarantine_release("U-KEPT", damage, adm))  # pressed again
    assert {u["stock_id"]: u["status"] for u in db.stock_units.find({})} == {
        "U-KEPT": "DAMAGED", "U-BACK": "DAMAGED"}
    pnl = _pnl_range("2026-11-01", "2099-12-31")
    # Two sales at 500; each piece gave 500 back (U-BACK at its release,
    # U-KEPT at its damage) and lost 500 on the Stock loss line.
    assert pnl["returns_cogs_reversal"] == 1000.0
    assert pnl["stock_loss"] == 1000.0
    assert pnl["cogs"] == 1000.0
    assert sorted(r["stock_id"] for r in db.stock_shrinkage.find({})) == ["U-BACK", "U-KEPT"]
    # Residual p3f2, the report doors (they do not net customer returns):
    # two sale lines at 500, U-KEPT's loss row answered by its own sale line
    # (not costed again), U-BACK's loss a real loss of a piece that had gone
    # back on sale: 1500 -- the statement's 1000 plus U-BACK's un-netted
    # return, exactly. Never 2000.
    books, (evr, by_store, by_cat, kpi) = _cost_doors(db, monkeypatch)
    assert books == (1000.0, 1000.0, 1000.0)
    assert (evr, by_store) == (1500.0, {"S1": 1500.0})
    assert by_cat == {"Other": 1000.0, "Stock loss / shrinkage": 500.0}
    assert kpi == -500.0  # this month, no sales: U-BACK's loss alone


def test_d162_a_returned_piece_damaged_before_the_return_notes_it_is_still_one_cost(db, monkeypatch):
    """Residual rr1-2. The return's stock step set the piece aside but its
    record write (quarantined_stock_ids) landed only later (Update stock /
    the hourly sweep); an admin wrote it off as DAMAGE in between. One sale
    of a 500-cost piece, one piece lost: one cost in COGS, whatever the
    order of the two steps -- and pressing DAMAGE again, or the piece coming
    back and being damaged again, adds nothing."""
    from api.routers import item_events as ie_router
    from database.repositories.product_repository import StockRepository

    repo = StockRepository(db.stock_units)
    monkeypatch.setattr(ie_router, "_get_db", lambda: db)
    monkeypatch.setattr(ie_router, "get_stock_repository", lambda: repo)
    adm = {"user_id": "adm", "roles": ["ADMIN"], "store_ids": [], "active_store_id": None}
    db.products.insert_one({"product_id": "P1", "cost_price": 500.0})
    db.orders.insert_one(_order("O-X", created_at=datetime(2026, 11, 4, 5, 0)))
    db.returns.insert_one({**_ret("R-X", "2026-11-05T05:00:00+00:00", condition="DAMAGED", applied=False),
                           "order_id": "O-X", "quarantined_stock_ids": []})
    db.stock_units.insert_one({"stock_id": "U-X", "product_id": "P1", "store_id": "S1",
                               "status": "QUARANTINED", "barcode": "BC-U-X", "quantity": 1,
                               "quarantine_reason": "CUSTOMER_RETURN_DAMAGED"})
    damage = ie_router.QuarantineReleaseRequest(disposition="DAMAGE")
    asyncio.run(ie_router.quarantine_release("U-X", damage, adm))
    # The sweep / Update stock notes the set-aside piece on the return.
    db.returns.update_one({"return_id": "R-X"}, {"$set": {"quarantined_stock_ids": ["U-X"]}})
    pnl = _pnl_range("2026-11-01", "2099-12-31")
    assert pnl["cogs"] == 500.0  # one sale, one piece lost: one cost
    assert pnl["stock_loss"] == 500.0  # D162: on the Stock loss line
    assert pnl["returns_cogs_reversal"] == 500.0  # its sale cost came back that day
    asyncio.run(ie_router.quarantine_release("U-X", damage, adm))  # pressed again
    assert _pnl_range("2026-11-01", "2099-12-31") == pnl
    # Back in play (set aside again: the loss is taken back AND the sale
    # cost charged back -- held at its sale cost, as a piece never damaged,
    # rr2), then damaged again: one loss again.
    asyncio.run(ie_router.quarantine_in("U-X", ie_router.QuarantineInRequest(reason="DEFECTIVE"), adm))
    back = _pnl_range("2026-11-01", "2099-12-31")
    assert (back["cogs"], back["stock_loss"], back["returns_cogs_reversal"]) == (500.0, 0.0, 0.0)
    asyncio.run(ie_router.quarantine_release("U-X", damage, adm))
    again = _pnl_range("2026-11-01", "2099-12-31")
    assert (again["cogs"], again["stock_loss"], again["returns_cogs_reversal"]) == (500.0, 500.0, 500.0)



def _undo_fails(db, monkeypatch, ie_router, adm, sid="U-X"):
    """Quarantine a DAMAGED piece: the move saves, then its loss-row undo
    raises -- a 503 naming the press that finishes it."""
    from fastapi import HTTPException

    from api.services import product_cost, writeoff_itc

    def _boom(*_a, **_k):
        raise RuntimeError("undo did not save")
    with monkeypatch.context() as m:
        m.setattr(product_cost, "reverse_stock_loss", _boom)
        with pytest.raises(HTTPException) as err:
            asyncio.run(ie_router.quarantine_in(sid, ie_router.QuarantineInRequest(reason="DEFECTIVE"), adm))
    assert (err.value.status_code, err.value.detail) == (503, writeoff_itc.UNDO_UNFINISHED)
    assert db.stock_units.find_one({"stock_id": sid})["status"] == "QUARANTINED"


def test_d162_f5_a_plain_piece_whose_undo_did_not_save_is_finished_by_pressing_quarantine_again(db, monkeypatch):
    """Residual f5. A plain piece costing 500 written off as DAMAGE, put back
    in quarantine, its undo cut off: stuck at 500 on the Stock loss line for
    a piece we hold. Pressing Quarantine again (the 500 says so) takes it
    back -- 0 / 0 -- and a further press is a plain 409 that adds nothing."""
    from fastapi import HTTPException

    from api.routers import item_events as ie_router
    from database.repositories.product_repository import StockRepository

    repo = StockRepository(db.stock_units)
    monkeypatch.setattr(ie_router, "_get_db", lambda: db)
    monkeypatch.setattr(ie_router, "get_stock_repository", lambda: repo)
    adm = {"user_id": "adm", "roles": ["ADMIN"], "store_ids": [], "active_store_id": None}
    db.products.insert_one({"product_id": "P1", "cost_price": 500.0})
    db.stock_units.insert_one({"stock_id": "U-P", "product_id": "P1", "store_id": "S1",
                               "status": "QUARANTINED", "barcode": "BC-U-P", "quantity": 1})
    asyncio.run(ie_router.quarantine_release(
        "U-P", ie_router.QuarantineReleaseRequest(disposition="DAMAGE"), adm))
    pnl = _pnl_range("2026-11-01", "2099-12-31")
    assert (pnl["stock_loss"], pnl["cogs"]) == (500.0, 500.0)
    _undo_fails(db, monkeypatch, ie_router, adm, sid="U-P")
    stuck = _pnl_range("2026-11-01", "2099-12-31")
    assert (stuck["stock_loss"], stuck["cogs"]) == (500.0, 500.0)  # the reported stuck state
    out = asyncio.run(ie_router.quarantine_in("U-P", ie_router.QuarantineInRequest(reason="DEFECTIVE"), adm))
    assert out["message"] == "Damage write-off taken back"
    done = _pnl_range("2026-11-01", "2099-12-31")
    assert (done["stock_loss"], done["cogs"]) == (0.0, 0.0)
    with pytest.raises(HTTPException) as again:
        asyncio.run(ie_router.quarantine_in("U-P", ie_router.QuarantineInRequest(reason="DEFECTIVE"), adm))
    assert again.value.status_code == 409
    assert _pnl_range("2026-11-01", "2099-12-31") == done
    # Written off again later: one loss again.
    asyncio.run(ie_router.quarantine_release(
        "U-P", ie_router.QuarantineReleaseRequest(disposition="DAMAGE"), adm))
    again_pnl = _pnl_range("2026-11-01", "2099-12-31")
    assert (again_pnl["stock_loss"], again_pnl["cogs"]) == (500.0, 500.0)


@pytest.mark.parametrize("path, want", [
    # (cogs, stock_loss, returns_cogs_reversal) over the whole range.
    ([], (500.0, 0.0, 0.0)),  # untouched: held at its sale cost
    (["RTV"], (500.0, 0.0, 0.0)),  # straight to the supplier: stays in COGS
    (["DAMAGE", "UNDO"], (500.0, 0.0, 0.0)),  # damage undone: as untouched
    (["DAMAGE", "UNDO", "RTV"], (500.0, 0.0, 0.0)),  # as straight RTV
    (["DAMAGE", "UNDO", "RESTOCK"], (0.0, 0.0, 500.0)),  # back on sale: cost back
    (["RESTOCK", "QUARANTINE", "DAMAGE", "UNDO"], (0.0, 0.0, 500.0)),  # gave back at release
    (["DAMAGE"], (500.0, 500.0, 500.0)),  # D162: on the Stock loss line
    # rr3: the undo did not save (status moved, loss row left open); the next
    # move closes the stale row with an undo dated after that move.
    (["DAMAGE", "UNDO_FAILS", "DAMAGE"], (500.0, 500.0, 500.0)),  # as DAMAGE once
    (["DAMAGE", "UNDO_FAILS", "RESTOCK"], (0.0, 0.0, 500.0)),  # back on sale: cost back
    (["DAMAGE", "UNDO_FAILS", "RTV"], (500.0, 0.0, 0.0)),  # as straight RTV
    # f5: the press the failed undo's 500 names finishes it while the piece
    # sits in quarantine -- as a damage undone.
    (["DAMAGE", "UNDO_FAILS", "UNDO"], (500.0, 0.0, 0.0)),
])
@pytest.mark.parametrize("known", [True, False])
def test_d162_rr2_a_set_aside_piece_is_one_cost_whatever_path_it_took(db, monkeypatch, path, want, known):
    """Residual rr2. A customer-returned piece the return set aside: a DAMAGE
    gives its sale cost back on the loss row's day, and that damage undone
    (set aside again) charges it back on the undo day, so the same physical
    end state is the same COGS whatever path reached it -- a mistaken DAMAGE
    reversed moves nothing, and DAMAGE -> undo -> RTV equals a straight RTV.
    Residual p3f2 (known=False): a piece of unknown cost (no cost_at_sale,
    no catalogue cost) -- the statement prices its sale at the 60% estimate
    (571.43) and its loss row carries 0; the report doors cost its line at
    0, so they take nothing off for it either (never a negative COGS)."""
    from api.routers import item_events as ie_router
    from database.repositories.product_repository import StockRepository

    repo = StockRepository(db.stock_units)
    monkeypatch.setattr(ie_router, "_get_db", lambda: db)
    monkeypatch.setattr(ie_router, "get_stock_repository", lambda: repo)
    adm = {"user_id": "adm", "roles": ["ADMIN"], "store_ids": [], "active_store_id": None}
    sale = 500.0
    if known:
        db.products.insert_one({"product_id": "P1", "cost_price": 500.0})
        db.orders.insert_one(_order("O-X", created_at=datetime(2026, 11, 4, 5, 0)))
    else:
        db.products.insert_one({"product_id": "P1"})
        order = _order("O-X", created_at=datetime(2026, 11, 4, 5, 0))
        order["items"][0].pop("cost_at_sale")
        db.orders.insert_one(order)
        sale = round(952.38 * 0.6, 2)  # the statement's 60% estimate
        # Same paths, scaled: the sale cost is the estimate, the loss row 0.
        want = (round((want[0] - want[1]) / 500.0 * sale, 2), 0.0, round(want[2] / 500.0 * sale, 2))
    db.returns.insert_one({**_ret("R-X", "2026-11-05T05:00:00+00:00", condition="DAMAGED", applied=False),
                           "order_id": "O-X", "quarantined_stock_ids": ["U-X"]})
    db.stock_units.insert_one({"stock_id": "U-X", "product_id": "P1", "store_id": "S1",
                               "status": "QUARANTINED", "barcode": "BC-U-X", "quantity": 1})
    from api.services import writeoff_itc

    for step in path:
        if step in ("UNDO", "QUARANTINE"):
            asyncio.run(ie_router.quarantine_in("U-X", ie_router.QuarantineInRequest(reason="DEFECTIVE"), adm))
        elif step == "UNDO_FAILS":  # the event commits, then its undo raises
            _undo_fails(db, monkeypatch, ie_router, adm)
        else:
            asyncio.run(ie_router.quarantine_release("U-X", ie_router.QuarantineReleaseRequest(disposition=step),
                                                     adm))
    pnl = _pnl_range("2026-11-01", "2099-12-31")
    assert (pnl["cogs"], pnl["stock_loss"], pnl["returns_cogs_reversal"]) == pytest.approx(want, abs=0.01)
    # Residual p3f2: every cost-of-goods door carries the piece ONCE. The
    # statement and its breakdowns agree; the four report doors, which do
    # not net customer returns, keep the sale line's 500 whatever the path
    # -- a damage never adds a second 500 on top of it (nor, at unknown
    # cost, takes off an estimate they never added).
    books, reports = _cost_doors(db, monkeypatch)
    assert books == pytest.approx((want[0],) * 3, abs=0.01)
    line = 500.0 if known else 0.0
    assert reports == (line, {"S1": line}, {"Other": line}, 0.0)
    for step in path:  # an undo pressed again, or a retry, adds nothing
        if step == "UNDO":
            writeoff_itc.undo_writeoff(db, db.stock_units.find_one({"stock_id": "U-X"}))
    if path[-1:] == ["DAMAGE"]:  # pressed again
        asyncio.run(ie_router.quarantine_release("U-X", ie_router.QuarantineReleaseRequest(disposition="DAMAGE"),
                                                 adm))
    assert _pnl_range("2026-11-01", "2099-12-31") == pnl


@pytest.mark.parametrize("door, fault", [
    ("restock", "lost-ack"), ("restock", "no-row"), ("restock", "no-row-twice"),
    ("lift", "lost-ack"), ("lift", "no-row"), ("lift", "no-row-twice"),
])
def test_p3f2_a_set_aside_piece_released_without_its_row_gives_its_sale_cost_back_once(
        db, monkeypatch, door, fault):
    """Residual p3f2-r2. A customer-returned piece set aside (the return's
    quarantine.in row on record) is put back on sale -- RESTOCK on the item
    door, or a lift -- and the release's status write lands without its
    acknowledgement or its ledger row. Its sale cost comes back on that row
    (customer_return_adjustments), so the press (or the press its 500 names)
    restores it: COGS 0, 500 given back once, every door agreeing. Pressing
    again adds nothing. Before: a 409 / silent 200, no row, COGS 500."""
    from fastapi import HTTPException

    from api.routers import inventory as inv
    from api.routers import item_events as ie_router
    from api.services import item_events as ie
    from database.repositories.product_repository import StockRepository

    repo = StockRepository(db.stock_units)
    monkeypatch.setattr(ie_router, "_get_db", lambda: db)
    monkeypatch.setattr(ie_router, "get_stock_repository", lambda: repo)
    monkeypatch.setattr(inv, "_get_db", lambda: db)
    monkeypatch.setattr(inv, "get_stock_repository", lambda: repo)
    adm = {"user_id": "adm", "roles": ["ADMIN"], "store_ids": [], "active_store_id": None}
    db.products.insert_one({"product_id": "P1", "cost_price": 500.0})
    db.orders.insert_one(_order("O-X", created_at=datetime(2026, 11, 4, 5, 0)))
    db.returns.insert_one({**_ret("R-X", "2026-11-05T05:00:00+00:00", condition="DAMAGED", applied=False),
                           "order_id": "O-X", "quarantined_stock_ids": ["U-X"]})
    db.stock_units.insert_one({"stock_id": "U-X", "product_id": "P1", "store_id": "S1",
                               "status": "QUARANTINED", "barcode": "BC-U-X", "quantity": 1})
    ie.record_post_write_event(db, event_type=ie.ItemEventType.QUARANTINE_IN, actor_id="return",
                               stock_id="U-X", from_state="SOLD", to_state="QUARANTINED", store_id="S1",
                               product_id="P1", source_type="RETURN", source_id="R-X",
                               at=datetime(2026, 11, 5, 5, 0, tzinfo=timezone.utc))
    if door == "restock":
        def press():
            return asyncio.run(ie_router.quarantine_release(
                "U-X", ie_router.QuarantineReleaseRequest(disposition="RESTOCK"), adm))
    else:
        def press():
            return asyncio.run(inv.lift_quarantine_stock_unit(
                "U-X", inv.LiftQuarantineRequest(lift_reason="put back by mistake"), adm))
    coll = type(db.stock_units)
    real_move, real_row, real_upd, fired = coll.find_one_and_update, coll.insert_one, coll.update_one, []
    misses = 2 if fault == "no-row-twice" else 1

    def move(self, flt, upd, *a, **k):
        out = real_move(self, flt, upd, *a, **k)
        if fault == "lost-ack" and self.name == "stock_units" and not fired                 and (upd.get("$set") or {}).get("status") == "AVAILABLE":
            fired.append(1)
            raise RuntimeError("AutoReconnect: acknowledgement lost")
        return out

    def upd_one(self, flt, upd, *a, **k):  # the lift's own status write
        out = real_upd(self, flt, upd, *a, **k)
        if fault == "lost-ack" and self.name == "stock_units" and not fired                 and (upd.get("$set") or {}).get("status") == "AVAILABLE":
            fired.append(1)
            raise RuntimeError("AutoReconnect: acknowledgement lost")
        return out

    def row(self, doc, *a, **k):
        if fault != "lost-ack" and self.name == "item_events" and doc.get("event_type") == "quarantine.out"                 and len(fired) < misses:
            fired.append(1)
            raise RuntimeError("ledger insert failed")
        return real_row(self, doc, *a, **k)

    with monkeypatch.context() as m:
        m.setattr(coll, "find_one_and_update", move)
        m.setattr(coll, "update_one", upd_one)
        m.setattr(coll, "insert_one", row)
        # One fault: finished in the press itself. Two: a 500 naming the
        # re-press, which finishes it (residual p3f3: exact answers only).
        if fault == "no-row-twice":
            with pytest.raises(HTTPException) as exc:
                press()
            assert exc.value.status_code == {"restock": 500, "lift": 503}[door]
            assert "again to finish it" in exc.value.detail
        out = press()
    assert fired and db.stock_units.find_one({"stock_id": "U-X"})["status"] == "AVAILABLE"
    assert out["message"] == {"restock": "Quarantine released (RESTOCK)", "lift": "Quarantine lifted"}[door]
    (row,) = db.item_events.find({"stock_id": "U-X", "event_type": "quarantine.out"})
    assert row["actor_id"] == "adm"
    pnl = _pnl_range("2026-11-01", "2099-12-31")
    assert (pnl["cogs"], pnl["stock_loss"], pnl["returns_cogs_reversal"]) == (0.0, 0.0, 500.0)
    books, _reports = _cost_doors(db, monkeypatch)
    assert books == (0.0, 0.0, 0.0)
    with pytest.raises(HTTPException) as again:
        press()
    assert again.value.status_code == 409
    assert _pnl_range("2026-11-01", "2099-12-31") == pnl


def _quarantine_world(db, monkeypatch):
    """The two quarantine doors on the mongomock books, audit rows captured."""
    from api.routers import inventory as inv
    from api.routers import item_events as ie_router
    from api.routers.inventory import quarantine as qmod
    from database.repositories.product_repository import StockRepository

    repo, audits = StockRepository(db.stock_units), []

    class _Audit:
        def create(self, doc):
            audits.append(doc)
    monkeypatch.setattr(qmod, "get_audit_repository", lambda: _Audit())
    for mod in (ie_router, inv):
        monkeypatch.setattr(mod, "_get_db", lambda: db)
        monkeypatch.setattr(mod, "get_stock_repository", lambda: repo)
    return inv, ie_router, audits


def test_p3f4_a_lift_from_an_older_cycle_never_finishes_another_doors_release(db, monkeypatch):
    """Residual p3f4 (fixture corrected p3f5). A piece PATCH-quarantined on
    30 Sep and lifted on 1 Oct is quarantined again through the item door
    (quarantine_in records a ledger row; quarantine_at and
    quarantine_lifted_at stay at the old cycle's). Its item-door RESTOCK
    loses its quarantine.out row twice (500, "Press Restock again"). A Lift
    pressed meanwhile is the plain 409: the 1 Oct lift is not this cycle's,
    so it writes no F21 row and no audit row in the old lifter's name.
    Restock pressed again then finishes its own release once. Before: the
    Lift answered 200 and booked the release as a 1 Oct lift by mgr-old."""
    from fastapi import HTTPException

    from api.services import item_events as ie

    inv, ie_router, audits = _quarantine_world(db, monkeypatch)
    adm = {"user_id": "adm", "roles": ["ADMIN"], "store_ids": [], "active_store_id": None}
    db.products.insert_one({"product_id": "P1", "cost_price": 500.0})
    # As the 30 Sep quarantine and the 1 Oct lift left it (both rows on record).
    db.stock_units.insert_one({"stock_id": "U-X", "product_id": "P1", "store_id": "S1", "status": "AVAILABLE",
                               "barcode": "BC-U-X", "quantity": 1,
                               "quarantine_at": datetime(2026, 9, 30, 5, 0), "quarantine_generation": "G1",
                               "quarantine_lifted_at": datetime(2026, 10, 1, 5, 0),
                               "quarantine_lifted_by": "mgr-old", "quarantine_lift_reason": "old reason"})
    for ev, frm, to, day, src in ((ie.ItemEventType.QUARANTINE_IN, "AVAILABLE", "QUARANTINED", 30, None),
                                  (ie.ItemEventType.QUARANTINE_OUT, "QUARANTINED", "AVAILABLE", 1, "lift:G1:None")):
        ie.record_post_write_event(db, event_type=ev, actor_id="mgr-old", stock_id="U-X", from_state=frm,
                                   to_state=to, store_id="S1", product_id="P1", source_type="F21", source_id=src,
                                   at=datetime(2026, 9 if day == 30 else 10, day, 5, 0, tzinfo=timezone.utc))
    asyncio.run(ie_router.quarantine_in("U-X", ie_router.QuarantineInRequest(reason="DEFECTIVE"), adm))
    u = db.stock_units.find_one({"stock_id": "U-X"})
    assert u["status"] == "QUARANTINED" and u["quarantine_at"] == datetime(2026, 9, 30, 5, 0)

    def restock():
        return asyncio.run(ie_router.quarantine_release(
            "U-X", ie_router.QuarantineReleaseRequest(disposition="RESTOCK"), adm))
    coll, fired = type(db.stock_units), []
    real_row = coll.insert_one

    def row(self, doc, *a, **k):
        if self.name == "item_events" and doc.get("event_type") == "quarantine.out" and len(fired) < 2:
            fired.append(1)
            raise RuntimeError("ledger insert failed")
        return real_row(self, doc, *a, **k)
    with monkeypatch.context() as m:
        m.setattr(coll, "insert_one", row)
        with pytest.raises(HTTPException) as first:
            restock()
    assert (first.value.status_code, len(fired)) == (500, 2) and "Press Restock again" in first.value.detail

    def outs():
        return list(db.item_events.find({"stock_id": "U-X", "event_type": "quarantine.out"}))
    with pytest.raises(HTTPException) as lift:
        asyncio.run(inv.lift_quarantine_stock_unit("U-X", inv.LiftQuarantineRequest(lift_reason="new reason x"), adm))
    assert lift.value.status_code == 409 and lift.value.detail["code"] == "not_quarantined"
    assert [r["source_id"] for r in outs()] == ["lift:G1:None"]  # only the old cycle's own
    assert [a for a in audits if a["action"] == "QUARANTINE_LIFTED"] == []

    assert restock()["message"] == "Quarantine released (RESTOCK)"
    old, out = sorted(outs(), key=lambda r: r["event_seq"])
    assert old["source_id"] == "lift:G1:None"
    assert out["source_type"] != "F21" and out["source_id"].startswith("restock-seq:") and out["actor_id"] == "adm"
    assert [a for a in audits if a["action"] == "QUARANTINE_LIFTED"] == []
    with pytest.raises(HTTPException) as again:  # finished: once
        restock()
    assert again.value.status_code == 409 and len(outs()) == 2


@pytest.mark.parametrize("misses", [1, 2])
def test_p3f4_a_lift_takes_back_a_standing_write_off_once_even_when_its_undo_fails(db, monkeypatch, misses):
    """Residual p3f4. A damaged piece re-quarantined whose write-off was not
    taken back (its GST reversal row and its D162 loss line standing) is
    lifted. The undo runs twice in the press, as the Quarantine doors'
    (writeoff_itc.undo_twice): one failure is still a 200. Two answer the
    503 that names the damage write-off and the Lift re-press -- the piece
    on sale, no row, no audit row -- and a second manager's press takes the
    reversal and the loss back once and writes ONE row and ONE audit row in
    the lifter's name, finished_by set. Before: one failure was a 503 with
    no row (and on a piece with no write-off it still named one)."""
    from fastapi import HTTPException

    from api.routers.inventory import quarantine as qmod
    from api.services import writeoff_itc as wo

    inv, ie_router, audits = _quarantine_world(db, monkeypatch)
    adm = {"user_id": "adm", "roles": ["ADMIN"], "store_ids": [], "active_store_id": None}
    mgr = {"user_id": "mgr-1", "roles": ["STORE_MANAGER"], "store_ids": ["S1"], "active_store_id": "S1"}
    mgr2 = {**mgr, "user_id": "mgr-2"}
    db.products.insert_one({"product_id": "P1", "cost_price": 500.0})
    db.stock_units.insert_one({"stock_id": "U-D", "product_id": "P1", "store_id": "S1", "status": "AVAILABLE",
                               "barcode": "BC-U-D", "quantity": 1, "cost_price": 500.0})
    asyncio.run(inv.quarantine_stock_unit("U-D", inv.QuarantineRequest(reason="DEFECTIVE"), mgr))
    asyncio.run(ie_router.quarantine_release("U-D", ie_router.QuarantineReleaseRequest(disposition="DAMAGE"), adm))
    # Its GST reversal (no bill in this world: the row written directly).
    db.get_collection(wo.COLLECTION).insert_one({
        "_id": "U-D", "kind": "REVERSAL", "stock_id": "U-D", "product_id": "P1", "store_id": "S1",
        "pieces": 1, "bill_id": "B1", "gstin": None, "unallocated": True, "entity_id": "E1",
        "period": "2026-12", "igst": 0.0, "cgst": 12.5, "sgst": 12.5, "share": 1.0, "after_seq": 0})
    real_undo, runs = wo.undo_writeoff, []

    def undo(*a, **k):
        runs.append(1)
        if len(runs) <= limit[0]:
            raise RuntimeError("AutoReconnect on a read")
        return real_undo(*a, **k)
    limit = [99]
    monkeypatch.setattr(wo, "undo_writeoff", undo)
    with pytest.raises(HTTPException) as requar:  # re-quarantined, its write-off left standing
        asyncio.run(inv.quarantine_stock_unit("U-D", inv.QuarantineRequest(reason="DEFECTIVE"), mgr))
    assert (requar.value.status_code, requar.value.detail) == (503, wo.UNDO_UNFINISHED)

    def standing():
        losses = list(db.stock_shrinkage.find({"stock_id": "U-D"}))
        return (db.get_collection(wo.COLLECTION).count_documents({"_id": "U-D"}),
                sum(1 for r in losses if r.get("source") == "QUARANTINE_DAMAGE"),
                sum(1 for r in losses if r.get("source") == "QUARANTINE_DAMAGE_UNDONE"))
    assert standing() == (1, 1, 0)

    def outs():
        return [r for r in db.item_events.find({"stock_id": "U-D", "event_type": "quarantine.out"})
                if r.get("source_type") == "F21"]

    def lifted():
        return [a for a in audits if a["action"] == "QUARANTINE_LIFTED"]
    lift = inv.LiftQuarantineRequest(lift_reason="mis-quarantine correction")
    runs.clear()
    limit[0] = misses
    if misses == 2:
        with pytest.raises(HTTPException) as stop:
            asyncio.run(inv.lift_quarantine_stock_unit("U-D", lift, mgr))
        assert (stop.value.status_code, stop.value.detail) == (503, qmod.LIFT_UNDO_UNFINISHED)
        assert db.stock_units.find_one({"stock_id": "U-D"})["status"] == "AVAILABLE"
        assert (outs(), lifted(), standing()) == ([], [], (1, 1, 0))
        out = asyncio.run(inv.lift_quarantine_stock_unit("U-D", lift, mgr2))
    else:
        out = asyncio.run(inv.lift_quarantine_stock_unit("U-D", lift, mgr))
    assert out["message"] == "Quarantine lifted" and len(runs) == misses + 1
    assert standing() == (0, 1, 1)  # reversal deleted, the loss line taken back once
    (row,) = outs()
    (audit,) = lifted()
    assert row["actor_id"] == audit["user_id"] == "mgr-1"
    assert audit["detail"].get("finished_by") == ("mgr-2" if misses == 2 else None)
    for who in (mgr, mgr2):
        with pytest.raises(HTTPException) as again:
            asyncio.run(inv.lift_quarantine_stock_unit("U-D", lift, who))
        assert again.value.status_code == 409
    assert (len(outs()), len(lifted()), standing()) == (1, 1, (0, 1, 1))


def _damaged_requarantined(db, monkeypatch):
    """A damaged piece re-quarantined whose write-off was NOT taken back:
    its GST reversal row and its D162 loss line standing (the Quarantine
    door's undo failed, 503). Returns the world, the undo switch, standing()."""
    from fastapi import HTTPException

    from api.services import writeoff_itc as wo

    inv, ie_router, audits = _quarantine_world(db, monkeypatch)
    adm = {"user_id": "adm", "roles": ["ADMIN"], "store_ids": [], "active_store_id": None}
    mgr = {"user_id": "mgr-1", "roles": ["STORE_MANAGER"], "store_ids": ["S1"], "active_store_id": "S1"}
    db.products.insert_one({"product_id": "P1", "cost_price": 500.0})
    db.stock_units.insert_one({"stock_id": "U-D", "product_id": "P1", "store_id": "S1", "status": "AVAILABLE",
                               "barcode": "BC-U-D", "quantity": 1, "cost_price": 500.0})
    asyncio.run(inv.quarantine_stock_unit("U-D", inv.QuarantineRequest(reason="DEFECTIVE"), mgr))
    asyncio.run(ie_router.quarantine_release("U-D", ie_router.QuarantineReleaseRequest(disposition="DAMAGE"), adm))
    db.get_collection(wo.COLLECTION).insert_one({
        "_id": "U-D", "kind": "REVERSAL", "stock_id": "U-D", "product_id": "P1", "store_id": "S1",
        "pieces": 1, "bill_id": "B1", "gstin": None, "unallocated": True, "entity_id": "E1",
        "period": "2026-12", "igst": 0.0, "cgst": 12.5, "sgst": 12.5, "share": 1.0, "after_seq": 0})
    real_undo, runs, limit = wo.undo_writeoff, [], [99]

    def undo(*a, **k):
        runs.append(1)
        if len(runs) <= limit[0]:
            raise RuntimeError("AutoReconnect on a read")
        return real_undo(*a, **k)
    monkeypatch.setattr(wo, "undo_writeoff", undo)
    with pytest.raises(HTTPException) as requar:
        asyncio.run(inv.quarantine_stock_unit("U-D", inv.QuarantineRequest(reason="DEFECTIVE"), mgr))
    assert (requar.value.status_code, requar.value.detail) == (503, wo.UNDO_UNFINISHED)

    def standing():
        losses = list(db.stock_shrinkage.find({"stock_id": "U-D"}))
        return (db.get_collection(wo.COLLECTION).count_documents({"_id": "U-D"}),
                sum(1 for r in losses if r.get("source") == "QUARANTINE_DAMAGE"),
                sum(1 for r in losses if r.get("source") == "QUARANTINE_DAMAGE_UNDONE"))
    assert standing() == (1, 1, 0)
    runs.clear()
    return ie_router, adm, runs, limit, standing


def _outs(db, sid):
    return [r for r in db.item_events.find({"stock_id": sid, "event_type": "quarantine.out"})
            if r.get("from_state") == "QUARANTINED" and r.get("to_state") != "DAMAGED"]


def _release(ie_router, sid, disp, who):
    return asyncio.run(ie_router.quarantine_release(sid, ie_router.QuarantineReleaseRequest(disposition=disp), who))


@pytest.mark.parametrize("disp,state", [("RESTOCK", "AVAILABLE"), ("RTV", "RTV")])
@pytest.mark.parametrize("misses", [1, 2])
def test_p3f5_item_door_release_takes_back_a_standing_write_off_or_names_the_check(db, monkeypatch, disp,
                                                                                   state, misses):
    """Residual p3f5. The item door's RESTOCK / RTV of a piece whose damage
    write-off still stands runs the undo twice (writeoff_itc.undo_twice).
    One failure: 200, the GST reversal row deleted and the D162 loss line
    taken back once, one release row. Two: the release row saved, so a
    re-press is a 409 -- the 500 names the Accountant check, and the
    reversal row and the loss line still stand. Before (item_events.py at
    6e28c43a): a raw RuntimeError on both."""
    from fastapi import HTTPException

    ie_router, adm, runs, limit, standing = _damaged_requarantined(db, monkeypatch)
    limit[0] = misses
    if misses == 1:
        assert _release(ie_router, "U-D", disp, adm)["message"] == f"Quarantine released ({disp})"
        assert standing() == (0, 1, 1)
    else:
        with pytest.raises(HTTPException) as stop:
            _release(ie_router, "U-D", disp, adm)
        assert stop.value.status_code == 500 and "Ask the Accountant" in stop.value.detail
        assert standing() == (1, 1, 0)
    assert runs == [1] * (misses + (misses == 1))  # 1 miss: the second run succeeded
    assert db.stock_units.find_one({"stock_id": "U-D"})["status"] == state
    assert len(_outs(db, "U-D")) == 1
    limit[0] = 0
    with pytest.raises(HTTPException) as again:
        _release(ie_router, "U-D", disp, adm)
    assert again.value.status_code == 409 and len(_outs(db, "U-D")) == 1
    assert standing() == ((0, 1, 1) if misses == 1 else (1, 1, 0))


def _ack_lost_once(db, m, target):
    """The release's status write lands, its acknowledgement lost (no row)."""
    coll, fired = type(db.stock_units), []
    real = coll.find_one_and_update

    def foau(self, flt, upd, *a, **k):
        r = real(self, flt, upd, *a, **k)
        if self.name == "stock_units" and (upd.get("$set") or {}).get("status") == target and not fired:
            fired.append(1)
            raise RuntimeError("AutoReconnect ack lost")
        return r
    m.setattr(coll, "find_one_and_update", foau)
    return fired


def test_p3f5_item_door_release_with_no_write_off_never_names_one(db, monkeypatch):
    """Residual p3f5 (review r4 probes A, B). A plain DEFECTIVE piece (no
    write-off) RESTOCKed on the item door while both undo runs fail:
    nothing stands to take back, so the release finishes (200) -- its row
    saved, or restored when the status write's acknowledgement was lost.
    Before: a 500 naming a damage write-off that does not exist, sending
    the user to the Accountant (and, acknowledgement lost, no row saved)."""
    from api.services import writeoff_itc as wo

    inv, ie_router, _ = _quarantine_world(db, monkeypatch)
    mgr = {"user_id": "mgr-1", "roles": ["STORE_MANAGER"], "store_ids": ["S1"], "active_store_id": "S1"}
    db.products.insert_one({"product_id": "P1", "cost_price": 500.0})

    def fails(*a, **k):
        raise RuntimeError("AutoReconnect")
    for sid, lost in (("U-A", False), ("U-B", True)):
        db.stock_units.insert_one({"stock_id": sid, "product_id": "P1", "store_id": "S1", "status": "AVAILABLE",
                                   "barcode": f"BC-{sid}", "quantity": 1})
        asyncio.run(inv.quarantine_stock_unit(sid, inv.QuarantineRequest(reason="DEFECTIVE"), mgr))
        with monkeypatch.context() as m:
            m.setattr(wo, "undo_writeoff", fails)
            fired = _ack_lost_once(db, m, "AVAILABLE") if lost else []
            assert _release(ie_router, sid, "RESTOCK", mgr)["message"] == "Quarantine released (RESTOCK)"
        assert fired == ([1] if lost else [])
        assert db.stock_units.find_one({"stock_id": sid})["status"] == "AVAILABLE"
        assert len(_outs(db, sid)) == 1
    assert db.get_collection(wo.COLLECTION).count_documents({}) == 0 and db.stock_shrinkage.count_documents({}) == 0


def test_p3f5_item_door_release_unsaved_with_a_write_off_names_the_re_press(db, monkeypatch):
    """Residual p3f5. A RESTOCK of a piece whose write-off stands: the status
    write lands with its acknowledgement lost (no row) and both undo runs
    fail. The 500 names the write-off AND the Restock re-press (the row not
    saved, the re-press finishes it), never the Accountant; Restock again
    takes the write-off back once and writes ONE row."""
    from fastapi import HTTPException

    ie_router, adm, runs, limit, standing = _damaged_requarantined(db, monkeypatch)
    limit[0] = 2
    with monkeypatch.context() as m:
        fired = _ack_lost_once(db, m, "AVAILABLE")
        with pytest.raises(HTTPException) as stop:
            _release(ie_router, "U-D", "RESTOCK", adm)
    assert fired == [1] and stop.value.status_code == 500
    assert "Press Restock again" in stop.value.detail and "damage write-off" in stop.value.detail
    assert "Accountant" not in stop.value.detail
    assert standing() == (1, 1, 0) and _outs(db, "U-D") == []
    limit[0] = 0
    assert _release(ie_router, "U-D", "RESTOCK", adm)["message"] == "Quarantine released (RESTOCK)"
    assert standing() == (0, 1, 1) and len(_outs(db, "U-D")) == 1
    with pytest.raises(HTTPException) as again:
        _release(ie_router, "U-D", "RESTOCK", adm)
    assert again.value.status_code == 409 and standing() == (0, 1, 1) and len(_outs(db, "U-D")) == 1


def test_p3f5_a_restored_row_counts_so_restock_never_answers_a_stuck_lift(db, monkeypatch):
    """Residual p3f5 (review r4 probe C). Cycle 1: an item-door RESTOCK
    loses its acknowledgement and its row is restored (restock-seq:<stamp>,
    a new event_seq; the stamp stays). Cycle 2: PATCH quarantine, then a
    Lift whose ledger row fails twice (503 "Press Lift again"). RESTOCK on
    the item door is now the plain 409: the restored row counts as the
    stamp's (_left_unrecorded). Before: 200 "Quarantine released", cycle
    1's old row handed back, nothing written. Lift again finishes, once."""
    from fastapi import HTTPException

    inv, ie_router, audits = _quarantine_world(db, monkeypatch)
    mgr = {"user_id": "mgr-1", "roles": ["STORE_MANAGER"], "store_ids": ["S1"], "active_store_id": "S1"}
    db.products.insert_one({"product_id": "P1", "cost_price": 500.0})
    db.stock_units.insert_one({"stock_id": "U-C", "product_id": "P1", "store_id": "S1", "status": "AVAILABLE",
                               "barcode": "BC-U-C", "quantity": 1})
    asyncio.run(ie_router.quarantine_in("U-C", ie_router.QuarantineInRequest(reason="DEFECTIVE"), mgr))
    with monkeypatch.context() as m:
        assert _ack_lost_once(db, m, "AVAILABLE") is not None
        assert _release(ie_router, "U-C", "RESTOCK", mgr)["message"] == "Quarantine released (RESTOCK)"
    stamp = db.stock_units.find_one({"stock_id": "U-C"})["last_event_seq"]
    (restored,) = _outs(db, "U-C")
    assert restored["source_id"] == f"restock-seq:{stamp}" and restored["event_seq"] != stamp

    asyncio.run(inv.quarantine_stock_unit("U-C", inv.QuarantineRequest(reason="DEFECTIVE"), mgr))
    coll, f2 = type(db.stock_units), []
    real_ins = coll.insert_one

    def ins(self, doc, *a, **k):
        if self.name == "item_events" and doc.get("event_type") == "quarantine.out" and len(f2) < 2:
            f2.append(1)
            raise RuntimeError("insert failed")
        return real_ins(self, doc, *a, **k)
    lift = inv.LiftQuarantineRequest(lift_reason="mis-quarantine x")
    with monkeypatch.context() as m:
        m.setattr(coll, "insert_one", ins)
        with pytest.raises(HTTPException) as stuck:
            asyncio.run(inv.lift_quarantine_stock_unit("U-C", lift, mgr))
    assert stuck.value.status_code == 503 and "Press Lift again" in stuck.value.detail
    with pytest.raises(HTTPException) as restock:
        _release(ie_router, "U-C", "RESTOCK", mgr)
    assert restock.value.status_code == 409 and restock.value.detail["code"] == "not_quarantined"
    assert len(_outs(db, "U-C")) == 1
    assert asyncio.run(inv.lift_quarantine_stock_unit("U-C", lift, mgr))["message"] == "Quarantine lifted"
    outs = sorted(_outs(db, "U-C"), key=lambda r: r["event_seq"])
    assert [r["source_type"] for r in outs] == ["MANUAL", "F21"]
    assert len([a for a in audits if a["action"] == "QUARANTINE_LIFTED"]) == 1


def test_d162_rr2_a_damage_undone_next_month_leaves_the_damage_month_closed(db, monkeypatch):
    """Residual rr2. The damage month keeps its figures (loss on the Stock
    loss line, sale cost back); the undo month carries the take-back of both
    -- never an edit of a closed month."""
    from api.routers import item_events as ie_router
    from database.repositories.product_repository import StockRepository

    repo = StockRepository(db.stock_units)
    monkeypatch.setattr(ie_router, "_get_db", lambda: db)
    monkeypatch.setattr(ie_router, "get_stock_repository", lambda: repo)
    adm = {"user_id": "adm", "roles": ["ADMIN"], "store_ids": [], "active_store_id": None}
    db.products.insert_one({"product_id": "P1", "cost_price": 500.0})
    db.orders.insert_one(_order("O-X", created_at=datetime(2026, 11, 4, 5, 0)))
    db.returns.insert_one({**_ret("R-X", "2026-11-05T05:00:00+00:00", condition="DAMAGED", applied=False),
                           "order_id": "O-X", "quarantined_stock_ids": ["U-X"]})
    db.stock_units.insert_one({"stock_id": "U-X", "product_id": "P1", "store_id": "S1",
                               "status": "QUARANTINED", "barcode": "BC-U-X", "quantity": 1})
    asyncio.run(ie_router.quarantine_release(
        "U-X", ie_router.QuarantineReleaseRequest(disposition="DAMAGE"), adm))
    asyncio.run(ie_router.quarantine_in("U-X", ie_router.QuarantineInRequest(reason="DEFECTIVE"), adm))
    # Date the damage in November and its undo in January.
    db.stock_shrinkage.update_one({"source": "QUARANTINE_DAMAGE"},
                                  {"$set": {"written_off_at": "2026-11-20T05:00:00+00:00"}})
    db.stock_shrinkage.update_one({"source": "QUARANTINE_DAMAGE_UNDONE"},
                                  {"$set": {"written_off_at": "2027-01-10T05:00:00+00:00"}})
    nov = _pnl_range("2026-11-01", "2026-11-30")
    jan = _pnl_range("2027-01-01", "2027-01-31")
    assert (nov["cogs"], nov["stock_loss"], nov["returns_cogs_reversal"]) == (500.0, 500.0, 500.0)
    assert (jan["cogs"], jan["stock_loss"], jan["returns_cogs_reversal"]) == (0.0, -500.0, -500.0)
    # The report doors month by month (p3f2): the sale's 500 in November,
    # nothing in January -- the loss and its undo each answered on its day.
    assert _cost_doors(db, monkeypatch, "2026-11-01", "2026-11-30")[1][:3] == (500.0, {"S1": 500.0}, {"Other": 500.0})
    assert _cost_doors(db, monkeypatch, "2027-01-01", "2027-01-31")[1][:3] == (0.0, {"S1": 0.0}, {})

def test_l3_04_a_supplier_credit_on_a_services_bill_lowers_its_cost(db):
    db.vendor_bills.insert_many([
        _bill("RENT", expense_type="RENT", taxable_amount=500.0, tax_amount=90.0, total_amount=590.0,
              itc_eligible=True),
        _bill("GOODS", bill_kind="GOODS", grn_id="G1"),
    ])
    db.vendor_debit_notes.insert_many([
        {"debit_note_id": "DN1", "bill_id": "RENT", "vendor_id": "V", "store_id": "S1", "amount": 118.0,
         "date": "2026-11-10", "cn_type": "DISCOUNT_CN"},
        {"debit_note_id": "DN-DEC", "bill_id": "RENT", "vendor_id": "V", "store_id": "S1", "amount": 59.0,
         "date": "2026-12-01", "cn_type": "DISCOUNT_CN"},
        {"debit_note_id": "DN-GOODS", "bill_id": "GOODS", "vendor_id": "V", "store_id": "S1", "amount": 50.0,
         "date": "2026-11-10", "cn_type": "QUALITY_CN"},
    ])
    pnl = _pnl()
    # 500 cost, less the credit's cost share 118 * 500 / 590 = 100.
    assert pnl["expenses"]["Supplier bills: Rent / lease"] == 400.0
    assert pnl["total_expenses"] == 400.0
    assert _by_store()["S1"]["expenses"] == 400.0


@pytest.mark.parametrize("user", [MGR, AREA])
def test_l3_04_supplier_bill_money_stays_with_the_accounts_roles(db, user):
    db.vendor_bills.insert_one(_bill("RENT", expense_type="RENT", taxable_amount=50000.0, total_amount=50000.0))
    db.expenses.insert_one({"expense_id": "E1", "store_id": "S1", "category": "supplies", "amount": 100.0,
                            "status": "APPROVED", "expense_date": "2026-11-05"})
    seen = asyncio.run(pnl_mod.get_pnl(store_id="S1", current_user=user, **RANGE))
    assert not any(h.startswith("Supplier bills") for h in seen["expenses"])
    assert seen["total_expenses"] == 100.0
    assert seen["expenses_partially_restricted"] is True
    acct = asyncio.run(pnl_mod.get_pnl(store_id="S1", current_user=ACCT, **RANGE))
    assert acct["expenses"]["Supplier bills: Rent / lease"] == 50000.0
    assert acct["total_expenses"] == 50100.0


# --------------------------------------------------------------------------
# Review round 2 (PR #1423): RUN-04 on the category P&L, the Goods-back door,
# a retried restock's month; L3-04 a STOCK-typed services bill
# --------------------------------------------------------------------------


def _pnl_range(frm, to):
    return asyncio.run(pnl_mod.get_pnl(store_id=None, current_user=SU, from_date=frm, to_date=to))


def _by_category():
    return asyncio.run(pb.get_pnl_by_category(store_id=None, entity_id=None, current_user=SU, **RANGE))


def test_run_04_category_totals_agree_with_the_whole_business_pnl(db):
    db.orders.insert_one({
        "order_id": "O2", "store_id": "S1", "status": "DELIVERED", "payment_status": "PAID",
        "created_at": datetime(2026, 11, 4, 5, 0), "grand_total": 3000.0, "tax_amount": 142.86,
        "items": [
            {"item_id": "F", "product_id": "PF", "item_type": "FRAME", "quantity": 1, "unit_price": 952.38,
             "item_total": 1000.0, "taxable_value": 952.38, "gst_rate": 5.0, "cost_at_sale": 400.0},
            {"item_id": "L", "product_id": "PL", "item_type": "LENS", "quantity": 2, "unit_price": 952.38,
             "item_total": 2000.0, "taxable_value": 1904.76, "gst_rate": 5.0, "cost_at_sale": 300.0},
        ],
    })
    # One lens back, GOOD and restocked: its value and its cost leave LENS only.
    db.returns.insert_one({
        "return_id": "RC", "order_id": "O2", "store_id": "S1", "status": "COMPLETED",
        "created_at": "2026-11-06T05:00:00+00:00", "restock_applied": True, "restock_stock_ids": ["UL"],
        "items": [{"order_item_id": "L", "product_id": "PL", "return_qty": 1.0, "unit_price": 952.38,
                   "condition": "GOOD", "restock": True}],
        "gst_breakup": {"gross": 1000.0, "taxable": 952.38, "tax": 47.62},
    })
    pnl = _pnl()
    cat = _by_category()
    rows = {c["category"]: c for c in cat["categories"]}
    assert cat["total_revenue"] == pnl["revenue"] == 1904.76
    assert round(sum(c["cogs"] for c in rows.values()), 2) == pnl["cogs"] == 700.0
    assert (rows["FRAME"]["revenue"], rows["FRAME"]["cogs"]) == (952.38, 400.0)
    assert (rows["LENS"]["revenue"], rows["LENS"]["cogs"]) == (952.38, 300.0)


def _online_return(rid, refund_id, created_at, **kw):
    doc = {**_ret(rid, created_at, restock=False), "order_id": "O9", "shopify_refund_id": refund_id}
    doc.update(kw)
    return doc


def test_run_04_goods_back_on_a_shopify_refund_gives_the_cost_back(db):
    db.orders.insert_one(_order("O9"))  # October sale, cost 500 a piece
    db.stock_units.insert_many([{"stock_id": u, "product_id": "P1"} for u in ("U1", "U2")])
    db.returns.insert_many([
        # Refunded in October with the goods still out; the goods came back in November.
        _online_return("RA", "RF-A", "2026-10-20T05:00:00+00:00"),
        # Goods back pressed in October BEFORE the November confirm: November's.
        _online_return("RB", "RF-B", "2026-11-02T05:00:00+00:00"),
        # A historical order: booked to a stock-in task, no unit put back.
        _online_return("RC", "RF-C", "2026-10-20T05:00:00+00:00"),
        # Goods back in December: not November's.
        _online_return("RD", "RF-D", "2026-10-20T05:00:00+00:00"),
    ])
    db.shopify_refund_review.insert_many([
        {"review_id": "VA", "shopify_refund_id": "RF-A", "goods_back_at": "2026-11-08T05:00:00+00:00",
         "goods_restock": {"restock_applied": True, "restock_stock_ids": ["U1"]}},
        {"review_id": "VB", "shopify_refund_id": "RF-B", "goods_back_at": "2026-10-25T05:00:00+00:00",
         "goods_restock": {"restock_applied": True, "restock_stock_ids": ["U2"]}},
        {"review_id": "VC", "shopify_refund_id": "RF-C", "goods_back_at": "2026-11-08T05:00:00+00:00",
         "goods_restock": {"restock_applied": True, "restock_stock_ids": [], "stock_in_task": "T1"}},
        {"review_id": "VD", "shopify_refund_id": "RF-D", "goods_back_at": "2026-12-01T05:00:00+00:00",
         "goods_restock": {"restock_applied": True, "restock_stock_ids": ["U9"]}},
    ])
    nov = _pnl()
    assert nov["returns_taxable"] == 952.38  # RB's credit note only
    assert nov["returns_cogs_reversal"] == 1000.0  # U1 and U2, once each
    assert _by_store()["S1"]["cogs"] == -1000.0
    oct_ = _pnl_range("2026-10-01", "2026-10-31")
    assert oct_["returns_cogs_reversal"] == 0.0  # October is never changed


def test_run_04_a_retried_restock_gives_the_cost_back_in_the_retry_month(db):
    db.orders.insert_one(_order("O9"))
    db.returns.insert_one({**_ret("RR", "2026-10-20T05:00:00+00:00"), "order_id": "O9",
                           "restock_completed_at": "2026-11-08T05:00:00+00:00"})
    oct_ = _pnl_range("2026-10-01", "2026-10-31")
    assert (oct_["returns_taxable"], oct_["returns_cogs_reversal"]) == (952.38, 0.0)
    nov = _pnl()
    assert (nov["returns_taxable"], nov["returns_cogs_reversal"]) == (0.0, 500.0)


def test_l3_04_a_stock_typed_services_bill_is_not_charged_twice(db):
    db.vendor_bills.insert_many([_bill("STOCK", expense_type="STOCK"), _bill("REPAIRS")])
    assert _pnl()["total_expenses"] == 1000.0
    assert _by_store()["S1"]["expenses"] == 1000.0


# --------------------------------------------------------------------------
# Review round 3 (PR #1423, 1423-MF2) and decision D42
# --------------------------------------------------------------------------


def _confirmed_online_return(rid, refund_id, created_at, **kw):
    # As the real confirm / restock retry writes it when Goods back had put
    # the unit back first: the webhook's lines (GOOD, restock True) kept,
    # restock "applied" with nothing left to restock, no unit of its own.
    doc = {**_ret(rid, created_at), "order_id": "O9", "shopify_refund_id": refund_id,
           "restock_stock_ids": []}
    doc.update(kw)
    return doc


def test_run_04_one_piece_gives_its_cost_back_once_whichever_door_moved_it(db):
    db.orders.insert_one(_order("O9", items=[
        {"item_id": "L1", "product_id": "P1", "item_type": "FRAME", "quantity": 4, "unit_price": 1000.0,
         "item_total": 4000.0, "taxable_value": 3809.52, "gst_rate": 5.0, "cost_at_sale": 500.0}]))
    db.stock_units.insert_many([{"stock_id": u, "product_id": "P1"} for u in ("U1", "U2", "U3", "U4")])
    db.returns.insert_many([
        # Route B: Goods back pressed BEFORE the November confirm.
        _confirmed_online_return("RB", "RF-B", "2026-11-02T05:00:00+00:00"),
        # Route A: refunded in October, restock blocked; Goods back in November,
        # then the restock retry marked it applied with nothing to restock.
        _confirmed_online_return("RA", "RF-A", "2026-10-20T05:00:00+00:00",
                                 restock_completed_at="2026-11-10T05:00:00+00:00"),
        # The return's own restock and a Goods-back row name the same unit.
        _confirmed_online_return("RS", "RF-S", "2026-11-03T05:00:00+00:00", restock_stock_ids=["U3"]),
        # A counter return whose unit really went back: still given back.
        {**_ret("RC", "2026-11-04T05:00:00+00:00"), "order_id": "O9", "restock_stock_ids": ["U4"]},
    ])
    db.shopify_refund_review.insert_many([
        {"review_id": "VB", "shopify_refund_id": "RF-B", "goods_back_at": "2026-10-25T05:00:00+00:00",
         "goods_restock": {"restock_applied": True, "restock_stock_ids": ["U1"]}},
        {"review_id": "VA", "shopify_refund_id": "RF-A", "goods_back_at": "2026-11-08T05:00:00+00:00",
         "goods_restock": {"restock_applied": True, "restock_stock_ids": ["U2"]}},
        {"review_id": "VS", "shopify_refund_id": "RF-S", "goods_back_at": "2026-11-05T05:00:00+00:00",
         "goods_restock": {"restock_applied": True, "restock_stock_ids": ["U3"]}},
    ])
    nov = _pnl()
    # Four physical pieces back on sale (U1..U4), Rs 500 each, once.
    assert nov["returns_cogs_reversal"] == 2000.0
    assert _by_store()["S1"]["cogs"] == round(nov["cogs"], 2)
    cat = _by_category()
    assert round(sum(c["cogs"] for c in cat["categories"]), 2) == nov["cogs"]
    assert _pnl_range("2026-10-01", "2026-10-31")["returns_cogs_reversal"] == 0.0


def test_run_04_a_restock_that_put_nothing_back_gives_no_cost_back(db):
    # restock_applied with no unit landed (nothing resellable, a line the
    # online claim never covered): the piece is not on sale, its cost stays.
    db.orders.insert_one(_order("O9"))
    db.returns.insert_one({**_ret("RN", "2026-11-04T05:00:00+00:00"), "order_id": "O9",
                           "restock_stock_ids": []})
    assert _pnl()["returns_cogs_reversal"] == 0.0


def _historical(oid, **kw):
    # Our Shopify order-history import: a real sale, no cost snapshot (the
    # P&L used the 60% estimate: 0.6 x 952.38 = 571.43 a piece).
    doc = _order(oid, status="REFUNDED", historical=True, import_source="shopify_order_history",
                 items=[{"item_id": f"{oid}-L1", "product_id": "PH", "quantity": 2, "unit_price": 1000.0,
                         "item_total": 2000.0, "taxable_value": 1904.76, "gst_rate": 5.0}],
                 grand_total=2000.0, tax_amount=95.24)
    doc.update(kw)
    return doc


def _hist_note(oid, refund_id, created_at, taxable, tax, **kw):
    # As shopify_ingest._book_historical_refund_credit_notes stamps it: no lines.
    doc = {"return_id": f"RET-HIST-{refund_id}", "shopify_refund_id": refund_id, "order_id": oid,
           "store_id": "S1", "return_type": "CREDIT_NOTE", "source": "shopify_order_history",
           "status": "COMPLETED", "historical": True, "created_at": created_at,
           "gst_breakup": {"gross": round(taxable + tax, 2), "taxable": taxable, "tax": tax}}
    doc.update(kw)
    return doc


def _GOODS(oid):
    return [{"order_item_id": f"{oid}-L1", "product_id": "PH", "return_qty": 1.0, "unit_price": 1000.0}]


def test_d42_c_a_refunded_historical_order_gives_its_estimated_cost_back_with_its_credit_note(db):
    h3 = _historical("H3")
    # Goods back booked RH3's piece on its order line (D65: the press gives
    # back only the pieces it booked).
    h3["items"][0].update(returned_qty=1.0, restocked_refunds={"RF-H3": 1.0})
    db.orders.insert_many([_historical("H1"), _historical("H2"), h3])
    db.returns.insert_many([
        # The whole order refunded by amount-only refunds: the whole-order
        # note, in November. No line says goods came back (D45 b): no cost.
        _hist_note("H1", "orderfull:H1", "2026-11-06T05:00:00+00:00", 1904.76, 95.24),
        # A refund covered by the whole-order note: no money of its own.
        {**_hist_note("H1", "RH1b", "2026-11-06T05:00:00+00:00", 0, 0), "gst_breakup": {},
         "covered_by_ref": "SHOPIFY-HIST-REFUND-orderfull:1"},
        # Half the order refunded (one of two pieces): the importer stamps
        # the goods line the refund gave back.
        _hist_note("H2", "RH2", "2026-11-07T05:00:00+00:00", 952.38, 47.62, goods_lines=_GOODS("H2")),
        # A later refund through the live review on an imported order, its
        # line not restocked by Shopify, then Goods back (the goods came back
        # after all; it hands them to stock-in, no unit): its lines, any
        # condition.
        {**_ret("RH3", "2026-11-08T05:00:00+00:00", condition="DAMAGED", restock=False),
         "order_id": "H3", "shopify_refund_id": "RF-H3",
         "items": [{"order_item_id": "H3-L1", "product_id": "PH", "return_qty": 1.0, "unit_price": 952.38,
                    "condition": "DAMAGED", "restock": False}]},
        # December's note is December's.
        _hist_note("H3", "RH3-DEC", "2026-12-02T05:00:00+00:00", 952.38, 47.62, goods_lines=_GOODS("H3")),
    ])
    db.shopify_refund_review.insert_one(
        {"review_id": "VH3", "shopify_refund_id": "RF-H3", "goods_back_at": "2026-11-09T05:00:00+00:00",
         "goods_restock": {"restock_applied": True, "restock_stock_ids": [], "stock_in_task": "T1"}})
    piece = 0.6 * 952.38  # the sale's own 60% estimate, a piece
    nov = _pnl()
    assert nov["returns_taxable"] == round(1904.76 + 952.38 + 952.38, 2)
    assert nov["returns_cogs_reversal"] == round(2 * piece, 2)  # H2 one, H3 one; H1's note none
    assert _by_store()["S1"]["cogs"] == nov["cogs"]
    cat = _by_category()
    assert cat["total_revenue"] == nov["revenue"]
    assert round(sum(c["cogs"] for c in cat["categories"]), 2) == nov["cogs"]
    # The sale's month is untouched; December gets its own note's cost.
    assert _pnl_range("2026-12-01", "2026-12-31")["returns_cogs_reversal"] == round(piece, 2)


def test_d42_b_a_services_bill_typed_stock_is_refused_at_the_bill_door():
    from fastapi import HTTPException

    from api.routers import vendors as vd
    from api.services import ap_engine

    bill = vd.VendorBillCreate(bill_number="S-1", bill_date="2026-11-04", taxable_amount=1000.0,
                               total_amount=1000.0, bill_kind="SERVICES", expense_type="stock")
    with pytest.raises(HTTPException) as err:
        asyncio.run(vd.create_vendor_bill("V", bill, current_user=ACCT))
    assert err.value.status_code == 422
    assert err.value.detail["code"] == "SERVICES_BILL_NOT_STOCK"
    assert "goods bill" in err.value.detail["message"] and "goods receipt" in err.value.detail["message"]
    # One rule: goods with a receipt may still be typed STOCK.
    assert ap_engine.services_stock_refusal(ap_engine.BILL_KIND_GOODS, "STOCK") is None
    assert ap_engine.services_stock_refusal(ap_engine.BILL_KIND_SERVICES, "REPAIRS") is None


# --------------------------------------------------------------------------
# Decision D45 (b) and (c), PR #1423 round 5
# --------------------------------------------------------------------------


def test_d45_b_only_a_note_that_brought_goods_back_gives_a_historical_cost_back(db):
    # Rs 10,000 imported orders (cost 6,000 each); G2 also billed Rs 200 shipping.
    big = [{"item_id": "G-L1", "product_id": "PG", "item_type": "FRAME", "quantity": 1, "unit_price": 10000.0,
            "item_total": 10000.0, "taxable_value": 9523.81, "gst_rate": 5.0, "cost_at_sale": 6000.0}]
    ship = {"item_id": "G-S", "item_type": "SHIPPING", "quantity": 1, "unit_price": 200.0, "item_total": 200.0,
            "taxable_value": 169.49, "gst_rate": 18.0}
    db.orders.insert_many([
        _historical("G1", items=big), _historical("G2", items=big + [ship]),
        _historical("G3", items=big), _historical("G4", items=big), _historical("G5", items=big)])
    db.returns.insert_many([
        # A Rs 500 goodwill refund, stamped by the importer with no lines.
        _hist_note("G1", "RG1", "2026-11-06T05:00:00+00:00", 476.19, 23.81),
        # A shipping-only refund: the importer's note, and the live review's line.
        _hist_note("G2", "RG2", "2026-11-06T05:00:00+00:00", 169.49, 30.51),
        {**_ret("RG2L", "2026-11-07T05:00:00+00:00", restock=False), "order_id": "G2",
         "shopify_refund_id": "RF-G2",
         "items": [{"order_item_id": "G-S", "return_qty": 1.0, "unit_price": 200.0, "condition": "GOOD",
                    "restock": False}],
         "gst_breakup": {"gross": 200.0, "taxable": 169.49, "tax": 30.51}},
        # The whole order refunded (amount-only refunds): the whole-order
        # note. Nothing says goods came back: no cost back.
        _hist_note("G3", "orderfull:G3", "2026-11-08T05:00:00+00:00", 9523.81, 476.19),
        # A full refund of the frame line: the importer stamped its goods line.
        _hist_note("G4", "RG4", "2026-11-09T05:00:00+00:00", 9523.81, 476.19, goods_lines=[
            {"order_item_id": "G-L1", "product_id": "PG", "return_qty": 1.0, "unit_price": 10000.0}]),
        # A live refund of the frame in full that Shopify did NOT restock
        # (no_restock: the customer kept it), and no Goods back: money only.
        {**_ret("RG5", "2026-11-10T05:00:00+00:00", restock=False), "order_id": "G5",
         "shopify_refund_id": "RF-G5",
         "items": [{"order_item_id": "G-L1", "product_id": "PG", "return_qty": 1.0, "unit_price": 10000.0,
                    "condition": "GOOD", "restock": False}],
         "gst_breakup": {"gross": 10000.0, "taxable": 9523.81, "tax": 476.19}},
    ])
    nov = _pnl()
    assert nov["returns_cogs_reversal"] == 6000.0  # G4 only; G1, G2, G3 and G5 give back 0
    assert _by_store()["S1"]["cogs"] == nov["cogs"]
    cat = _by_category()
    assert cat["total_revenue"] == nov["revenue"]
    assert round(sum(c["cogs"] for c in cat["categories"]), 2) == nov["cogs"]


def test_d45_b_the_importer_stamps_only_goods_refunded_in_full(db, monkeypatch):
    from api.routers import returns as rr
    from api.services import shopify_ingest

    monkeypatch.setattr(rr, "_orders_coll", lambda: _Positional(db.orders))
    monkeypatch.setattr(rr, "_returns_coll", lambda: db.returns)

    order = {**_historical("I1", items=[
        {"item_id": "I1-L1", "product_id": "PI", "shopify_line_item_id": "LI1", "quantity": 1,
         "unit_price": 1000.0, "item_total": 1000.0, "taxable_value": 952.38, "tax_amount": 47.62,
         "gst_rate": 5.0},
        {"item_id": "I1-S", "item_type": "SHIPPING", "quantity": 1, "unit_price": 100.0, "item_total": 100.0,
         "taxable_value": 84.75, "tax_amount": 15.25, "gst_rate": 18.0}]), "shopify_order_id": "SH-I1"}
    db.orders.insert_one(dict(order))

    def refund(rid, paid, lines=True, shipping=0.0):
        return {"id": rid, "processed_at": "2026-11-06T05:00:00+00:00",
                "refund_line_items": [{"line_item_id": "LI1", "quantity": 1, "subtotal": 952.38,
                                       "total_tax": 47.62}] if lines else [],
                "refund_shipping_lines": [{"subtotal": 84.75, "total_tax": 15.25}] if shipping else [],
                "transactions": [{"kind": "refund", "status": "success", "amount": f"{paid:.2f}"}]}

    shopify_ingest._book_historical_refund_credit_notes(db, {
        "id": "SH-I1", "financial_status": "partially_refunded", "refunds": [
            refund("FULL", 1000.0), refund("GOODWILL", 500.0), refund("SHIP", 100.0, lines=False, shipping=100.0)]},
        order)
    docs = {d["shopify_refund_id"]: d for d in db.returns.find({}, {"_id": 0})}
    assert set(docs) == {"FULL", "GOODWILL", "SHIP"}
    assert [g["order_item_id"] for g in docs["FULL"]["goods_lines"]] == ["I1-L1"]
    assert "goods_lines" not in docs["GOODWILL"] and "goods_lines" not in docs["SHIP"]
    assert "items" not in docs["FULL"]  # the restock caps never read these


def test_d45_b_the_importer_stamps_no_goods_for_a_line_shopify_did_not_restock(db, monkeypatch):
    from api.routers import returns as rr
    from api.services import shopify_ingest

    monkeypatch.setattr(rr, "_orders_coll", lambda: _Positional(db.orders))
    monkeypatch.setattr(rr, "_returns_coll", lambda: db.returns)

    order = {**_historical("I2", items=[
        {"item_id": "I2-L1", "product_id": "PI", "shopify_line_item_id": "LI2", "quantity": 1,
         "unit_price": 1000.0, "item_total": 1000.0, "taxable_value": 952.38, "tax_amount": 47.62,
         "gst_rate": 5.0, "cost_at_sale": 600.0}]), "shopify_order_id": "SH-I2"}
    db.orders.insert_one(dict(order))
    # Refunded in full, "Restock" unticked (no_restock): the customer kept it.
    shopify_ingest._book_historical_refund_credit_notes(db, {
        "id": "SH-I2", "financial_status": "refunded", "refunds": [
            {"id": "KEPT", "processed_at": "2026-11-06T05:00:00+00:00",
             "refund_line_items": [{"line_item_id": "LI2", "quantity": 1, "subtotal": 952.38,
                                    "total_tax": 47.62, "restock_type": "no_restock"}],
             "transactions": [{"kind": "refund", "status": "success", "amount": "1000.00"}]}]},
        order)
    doc = db.returns.find_one({"shopify_refund_id": "KEPT"}, {"_id": 0})
    assert doc["gst_breakup"]["taxable"] == 952.38  # the GST note is booked as before
    assert "goods_lines" not in doc
    assert _pnl()["returns_cogs_reversal"] == 0.0


def _gb_review(db, monkeypatch, results):
    from api.services import shopify_refund as sr

    db.shopify_refund_review.insert_one({"review_id": "VG", "shopify_refund_id": "RF-G", "order_id": "O9",
                                         "store_id": "S1", "return_id": "RG", "proposed_restock": []})
    monkeypatch.setattr(sr, "_merge_fulfilment_context", lambda _o: True)
    monkeypatch.setattr(sr, "_cap_restock_to_returnable", lambda lines, _o, _r: (lines, None, False))
    feed = iter(results)
    monkeypatch.setattr(sr, "_restock_booked", lambda *_a, **_k: next(feed))
    # #1397's one claimed stock step (D129): Goods back places through
    # restock_refund, whose slot reads this fake db does not serve -- the
    # press's outcome is fed there, as above.
    monkeypatch.setattr(sr, "restock_refund", lambda *_a, **_k: next(feed))

    # The press stamps goods_landed with the real clock, and these asserts read
    # the November RANGE: pin the press inside November (it broke on 2026-12-01).
    class _NovClock(sr.datetime):
        @classmethod
        def now(cls, tz=None):
            return sr.datetime(2026, 11, 10, 5, 0, tzinfo=tz)

    monkeypatch.setattr(sr, "datetime", _NovClock)
    return lambda: sr.goods_back(db, db.shopify_refund_review.find_one({"review_id": "VG"}), user_id="u")


def _two_piece_order(db):
    db.orders.insert_one(_order("O9", items=[
        {"item_id": "L1", "product_id": "P1", "quantity": 2, "unit_price": 1000.0, "item_total": 2000.0,
         "taxable_value": 1904.76, "gst_rate": 5.0, "cost_at_sale": 500.0}]))
    db.stock_units.insert_many([{"stock_id": u, "product_id": "P1"} for u in ("U1", "U2")])


def test_d45_c1_a_partial_goods_back_gives_each_landed_piece_its_cost_back_once(db, monkeypatch):
    _two_piece_order(db)
    db.returns.insert_one({**_online_return("RG", "RF-G", "2026-11-02T05:00:00+00:00"),
                           "items": [{"order_item_id": "L1", "product_id": "P1", "return_qty": 2.0,
                                      "condition": "GOOD", "restock": False}],
                           "gst_breakup": {"gross": 2000.0, "taxable": 1904.76, "tax": 95.24}})
    press = _gb_review(db, monkeypatch, [
        {"applied": False, "restock_stock_ids": ["U1"]},  # U2's write failed
        {"applied": True, "restock_stock_ids": ["U2"]},   # the re-press puts U2 back
    ])
    assert press()["status"] == "not_restocked"
    row = db.shopify_refund_review.find_one({"review_id": "VG"})
    assert row["goods_back_at"] is None  # released for the re-press
    assert [e["stock_id"] for e in row["goods_landed"]] == ["U1"]
    assert _pnl()["returns_cogs_reversal"] == 500.0  # U1 is back on sale: its cost is back
    assert press()["status"] == "restocked"
    assert press()["status"] == "duplicate"
    nov = _pnl()
    assert nov["returns_cogs_reversal"] == 1000.0  # U1 and U2, once each
    assert _by_store()["S1"]["cogs"] == nov["cogs"]
    assert round(sum(c["cogs"] for c in _by_category()["categories"]), 2) == nov["cogs"]


def test_d45_c2_a_restock_waiting_for_its_retry_gives_landed_pieces_back_when_they_landed(db):
    _two_piece_order(db)
    db.returns.insert_one({**_ret("RP", "2026-10-20T05:00:00+00:00"), "order_id": "O9",
                           "restock_applied": False, "restock_stock_ids": ["U1"],
                           "items": [{"order_item_id": "L1", "product_id": "P1", "return_qty": 2.0,
                                      "condition": "GOOD", "restock": True}],
                           "gst_breakup": {"gross": 2000.0, "taxable": 1904.76, "tax": 95.24}})
    db.stock_audit.insert_one({"stock_id": "U1", "prior_status": "SOLD", "new_status": "AVAILABLE",
                               "source": "RETURN_RESTOCK", "return_id": "RP", "at": "2026-10-20T05:00:01+00:00"})
    assert _pnl_range("2026-10-01", "2026-10-31")["returns_cogs_reversal"] == 500.0  # U1 landed in October
    assert _pnl()["returns_cogs_reversal"] == 0.0
    # The November retry puts U2 back; U1 is never counted again.
    db.returns.update_one({"return_id": "RP"}, {"$set": {
        "restock_applied": True, "restock_stock_ids": ["U1", "U2"],
        "restock_completed_at": "2026-11-08T05:00:00+00:00"}})
    db.stock_audit.insert_one({"stock_id": "U2", "prior_status": "SOLD", "new_status": "AVAILABLE",
                               "source": "RETURN_RESTOCK", "return_id": "RP", "at": "2026-11-08T05:00:00+00:00"})
    assert _pnl_range("2026-10-01", "2026-10-31")["returns_cogs_reversal"] == 500.0
    nov = _pnl()
    assert nov["returns_cogs_reversal"] == 500.0
    assert _by_store()["S1"]["cogs"] == nov["cogs"]


def test_d45_c_a_landed_piece_whose_id_was_not_saved_still_gives_its_cost_back_once(db):
    # The unit went back on sale (its audit row is written) but the door then
    # failed to save the id on the return / review row (a fail-soft write).
    _two_piece_order(db)
    db.returns.insert_one({**_online_return("RG", "RF-G", "2026-11-02T05:00:00+00:00"),
                           "items": [{"order_item_id": "L1", "product_id": "P1", "return_qty": 2.0,
                                      "condition": "GOOD", "restock": False}],
                           "gst_breakup": {"gross": 2000.0, "taxable": 1904.76, "tax": 95.24}})
    db.stock_audit.insert_many([
        # Goods back keys its restock on the refund; a second row for the same unit counts once.
        {"stock_id": "U1", "new_status": "AVAILABLE", "source": "RETURN_RESTOCK", "return_id": "RF-G",
         "at": "2026-11-05T05:00:00+00:00"},
        {"stock_id": "U1", "new_status": "AVAILABLE", "source": "RETURN_RESTOCK", "return_id": "RG",
         "at": "2026-11-06T05:00:00+00:00"},
        # Another return's piece, and a set-aside move, are not this return's landing.
        {"stock_id": "U2", "new_status": "AVAILABLE", "source": "RETURN_RESTOCK", "return_id": "OTHER",
         "at": "2026-11-05T05:00:00+00:00"},
        {"stock_id": "U2", "new_status": "QUARANTINED", "source": "RETURN_RESTOCK", "return_id": "RG",
         "at": "2026-11-05T05:00:00+00:00"},
    ])
    nov = _pnl()
    assert nov["returns_cogs_reversal"] == 500.0
    assert _by_store()["S1"]["cogs"] == nov["cogs"]
    assert round(sum(c["cogs"] for c in _by_category()["categories"]), 2) == nov["cogs"]


# --------------------------------------------------------------------------
# Decision D64 (b), PR #1423 round 8
# --------------------------------------------------------------------------


def test_d64_b_goods_back_on_a_not_restocked_historical_refund_gives_cost_back_when_the_goods_landed(db):
    # Rs 10,000 imported orders (cost 6,000 each). Each refund's frame line
    # Shopify did NOT restock; Goods back later said the goods came back.
    big = [{"item_id": "G-L1", "product_id": "PG", "item_type": "FRAME", "quantity": 1, "unit_price": 10000.0,
            "item_total": 10000.0, "taxable_value": 9523.81, "gst_rate": 5.0, "cost_at_sale": 6000.0}]
    # Each press booked its refund's piece on the order line (D65).
    db.orders.insert_many([_historical(o, items=[{**big[0], "returned_qty": 1.0,
                                                  "restocked_refunds": {f"RF-{o}": 1.0}}])
                           for o in ("K1", "K2", "K3")])

    def _live(rid, oid, refund, at):
        return {**_ret(rid, at, restock=False), "order_id": oid, "shopify_refund_id": refund,
                "items": [{"order_item_id": "G-L1", "product_id": "PG", "return_qty": 1.0, "unit_price": 10000.0,
                           "condition": "GOOD", "restock": False}],
                "gst_breakup": {"gross": 10000.0, "taxable": 9523.81, "tax": 476.19}}

    db.returns.insert_many([
        _live("RK1", "K1", "RF-K1", "2026-11-10T05:00:00+00:00"),  # Goods back in December
        _live("RK2", "K2", "RF-K2", "2026-11-12T05:00:00+00:00"),  # Goods back in October, before the note
        _live("RK3", "K3", "RF-K3", "2026-11-14T05:00:00+00:00"),  # Goods back pressed, no landing date
    ])
    # As goods_back stamps a historical order (stock-in task, no unit).
    stamp = {"restock_applied": True, "restock_stock_ids": [], "stock_in_task": "T"}
    db.shopify_refund_review.insert_many([
        {"review_id": "VK1", "shopify_refund_id": "RF-K1", "goods_back_at": "2026-12-03T05:00:00+00:00",
         "goods_restock": stamp},
        {"review_id": "VK2", "shopify_refund_id": "RF-K2", "goods_back_at": "2026-10-30T05:00:00+00:00",
         "goods_restock": stamp},
        {"review_id": "VK3", "shopify_refund_id": "RF-K3", "goods_back_at": None, "goods_restock": stamp},
    ])
    nov = _pnl()
    # The money stays with each credit note, in November.
    assert nov["returns_taxable"] == round(3 * 9523.81, 2)
    # K2 landed before its note: dated at the note. K1 landed in December:
    # November's P&L is never changed by it. K3 has no landing date: no cost.
    assert nov["returns_cogs_reversal"] == 6000.0
    assert _by_store()["S1"]["cogs"] == nov["cogs"]
    assert round(sum(c["cogs"] for c in _by_category()["categories"]), 2) == nov["cogs"]
    dec = _pnl_range("2026-12-01", "2026-12-31")
    assert dec["returns_cogs_reversal"] == 6000.0  # K1, the month its goods landed
    assert dec["returns_taxable"] == 0.0  # no second credit note
    assert _pnl_range("2026-10-01", "2026-10-31")["returns_cogs_reversal"] == 0.0  # never before the note


# --------------------------------------------------------------------------
# Decision D65, PR #1423 round 9: a piece's cost comes back once
# --------------------------------------------------------------------------


def test_d65_goods_back_gives_back_only_the_pieces_it_booked_never_one_a_counter_return_took_back(db):
    # An imported order: frames A and B (Rs 10,000 each, cost 6,000 each) and
    # two pieces of C (Rs 10,000 each, cost 6,000 each).
    def frame(iid, pid, qty=1, **kw):
        return {"item_id": iid, "product_id": pid, "item_type": "FRAME", "quantity": qty, "unit_price": 10000.0,
                "item_total": 10000.0 * qty, "taxable_value": 9523.81 * qty, "gst_rate": 5.0,
                "cost_at_sale": 6000.0, **kw}

    db.orders.insert_one(_historical("M1", items=[
        # Each order line as the doors leave it (returns._claim_returnable_qty):
        # returned_qty counts every unit taken back, restocked_refunds what
        # this refund's restock booked. A: booked by the Goods back press.
        frame("M-A", "PA", returned_qty=1.0, restocked_refunds={"RF-M": 1.0}),
        # B: the counter return took it back; the press capped it out.
        frame("M-B", "PB", returned_qty=1.0),
        # C: one piece back at the counter, the other restocked by the
        # refund's confirm (its mark); the press had nothing left to book.
        frame("M-C", "PC", qty=2, returned_qty=2.0, restocked_refunds={"RF-M": 1.0}),
    ]))

    def piece(iid, pid, **kw):
        return {"order_item_id": iid, "product_id": pid, "return_qty": 1.0, "unit_price": 10000.0,
                "condition": "GOOD", **kw}

    money = {"gross": 10000.0, "taxable": 9523.81, "tax": 476.19}
    db.returns.insert_many([
        # The counter return of B and of one C, in November: their cost comes
        # back with their notes.
        {"return_id": "RC-M", "order_id": "M1", "store_id": "S1", "status": "COMPLETED",
         "created_at": "2026-11-05T05:00:00+00:00", "items": [piece("M-B", "PB"), piece("M-C", "PC")],
         "gst_breakup": {k: 2 * v for k, v in money.items()}},
        # Then Shopify refunds A (not restocked: no_restock), B and both C.
        # The proposal capped B and one C to not restocked (the counter
        # already took them back: the 'IMS already booked a return' row the
        # accountant confirmed anyway).
        {"return_id": "RS-M", "order_id": "M1", "store_id": "S1", "status": "COMPLETED",
         "shopify_refund_id": "RF-M", "created_at": "2026-11-10T05:00:00+00:00",
         "items": [piece("M-A", "PA", restock=False), piece("M-B", "PB", restock=False),
                   piece("M-C", "PC", restock=True), piece("M-C", "PC", restock=False)],
         "gst_breakup": {k: 4 * v for k, v in money.items()}},
    ])
    # Goods back pressed in December: A booked, its stock-in task raised.
    db.shopify_refund_review.insert_one(
        {"review_id": "VM", "shopify_refund_id": "RF-M", "goods_back_at": "2026-12-03T05:00:00+00:00",
         "goods_restock": {"restock_applied": True, "restock_stock_ids": [], "stock_in_task": "T"}})
    nov = _pnl()
    # B and one C at the counter, the other C restocked by the refund.
    assert nov["returns_cogs_reversal"] == 3 * 6000.0
    assert _by_store()["S1"]["cogs"] == nov["cogs"]
    assert round(sum(c["cogs"] for c in _by_category()["categories"]), 2) == nov["cogs"]
    # December: A only, the one piece the press booked. B and the second C
    # came back once already; their cost is never given back a second time.
    dec = _pnl_range("2026-12-01", "2026-12-31")
    assert dec["returns_cogs_reversal"] == 6000.0
    # Four pieces came back in all: four costs, across both months.
    assert nov["returns_cogs_reversal"] + dec["returns_cogs_reversal"] == 4 * 6000.0


# --------------------------------------------------------------------------
# Decision D66, PR #1423 round 10: one source for a historical piece's cost
# --------------------------------------------------------------------------

# Every order the counter return, the webhook, the confirm (or AUTO post) and
# Goods back can run in. counter: B at the counter; webhook: Shopify refunds A
# and B; confirm: the accountant confirms the queued row (blocked: the confirm
# could not book and left the restock open); goods: Goods back is pressed.
D66_DOORS = [
    ("off", "counter webhook confirm"), ("off", "counter webhook confirm goods"),
    ("off", "webhook counter confirm"), ("off", "webhook counter confirm goods"),
    ("off", "webhook counter goods confirm"), ("off", "webhook goods counter confirm"),
    ("off", "webhook confirm counter"), ("off", "webhook confirm goods counter"),
    ("off", "webhook blocked counter goods"), ("off", "webhook counter blocked goods"),
    # The /restock retry door on a blocked row: its stock-in task not saved
    # (nothing booked, yet the door stamps restock_completed_at), then saved.
    ("off", "webhook blocked retryfail goods"), ("off", "webhook blocked retryfail retry goods"),
    ("off", "webhook blocked retryfail counter goods"),
    ("on", "counter webhook confirm"), ("on", "counter webhook confirm goods"),
    ("on", "webhook counter"), ("on", "webhook counter goods"),
]


class _Positional:
    """mongomock writes items.$ to the FIRST element whatever $elemMatch
    matched (real Mongo writes the matched one) and cannot $addToSet by
    index, so the real order-line claims run through this: the element is
    found the way Mongo finds it, then written."""

    def __init__(self, coll):
        self.coll = coll

    def __getattr__(self, name):
        return getattr(self.coll, name)

    def find_one_and_update(self, match, update, **_kw):
        doc = self.coll.find_one(match)
        if doc is None:
            return None
        probe = mongomock.MongoClient().p.items
        probe.insert_many([{"_i": i, **it} for i, it in enumerate(doc["items"])])
        el = doc["items"][probe.find_one(match["items"]["$elemMatch"])["_i"]]
        for op, body in update.items():  # $inc / $addToSet / $pull on items.$.<path>
            for key, v in body.items():
                *path, last = key.split(".")[2:]
                tgt = el
                for p in path:
                    tgt = tgt.setdefault(p, {})
                if op == "$inc":
                    tgt[last] = tgt.get(last, 0) + v
                elif op == "$addToSet":
                    tgt[last] = tgt.get(last, []) + ([] if v in tgt.get(last, []) else [v])
                else:
                    tgt[last] = [x for x in tgt.get(last, []) if x != v]
        self.coll.replace_one({"_id": doc["_id"]}, doc)
        return doc


@pytest.mark.parametrize("a_kept", ["return", "no_restock"])
@pytest.mark.parametrize("auto, doors", D66_DOORS)
def test_d66_each_piece_cost_comes_back_once_whatever_order_the_doors_run(db, monkeypatch, auto, doors, a_kept):
    """Each door books through the REAL code (the counter's atomic claim,
    the Shopify caps and _hold_returned_qty's per-refund mark); the doc
    inserts mirror the doors. A (FRAME) and B (SUNGLASS) are one piece each,
    cost 6,000. B always comes back once (the counter, or the refund). A
    comes back when Shopify restocked it or Goods back booked it. Each door
    runs on its own day; no door may change a day already closed."""
    from api.routers import returns as rr
    from api.routers.finance._shared import customer_return_adjustments
    from api.services import shopify_refund as sr

    monkeypatch.setattr(rr, "_orders_coll", lambda: _Positional(db.orders))
    monkeypatch.setattr(rr, "_returns_coll", lambda: db.returns)
    line = {"quantity": 1, "unit_price": 10000.0, "item_total": 10000.0, "taxable_value": 9523.81,
            "gst_rate": 5.0, "cost_at_sale": 6000.0}
    db.orders.insert_one(_historical("D66", items=[
        {**line, "item_id": "D66-A", "product_id": "PA", "item_type": "FRAME"},
        {**line, "item_id": "D66-B", "product_id": "PB", "item_type": "SUNGLASS"}]))
    money = {"gross": 10000.0, "taxable": 9523.81, "tax": 476.19}
    st = {"day": 1, "queued": False, "posted": False, "pressed": False, "proposed": []}

    def order():
        return db.orders.find_one({"order_id": "D66"}, {"_id": 0})

    def cap(lines):
        return sr._cap_restock_to_returnable(lines, order(), "RF-D66")

    def post(at, blocked=False):
        st["posted"] = True
        db.returns.insert_one({
            "return_id": "RS-D66", "order_id": "D66", "store_id": "S1", "status": "COMPLETED",
            "shopify_refund_id": "RF-D66", "created_at": at, "restock_applied": not blocked,
            "items": [ln.model_dump() for ln in st["proposed"]],
            "gst_breakup": {k: 2 * v for k, v in money.items()}})
        if not blocked:  # _post_locked: re-capped, then booked (_restock_booked)
            sr._hold_returned_qty(order(), cap(st["proposed"])[0], "RF-D66")

    def run(door, at):
        if door == "counter":
            b = order()["items"][1]
            if rr._line_purchased_qty(b) - rr._units_already_back("D66", b)[0] >= 1 \
                    and rr._claim_returnable_qty("D66", b, 1.0):
                db.returns.insert_one({
                    "return_id": "RC-D66", "order_id": "D66", "store_id": "S1", "status": "COMPLETED",
                    "created_at": at, "gst_breakup": money,
                    "items": [{"order_item_id": "D66-B", "product_id": "PB", "return_qty": 1.0,
                               "unit_price": 9523.81, "condition": "GOOD"}]})
        elif door == "webhook":
            lines = [rr.ReturnLine(order_item_id="D66-A", product_id="PA", return_qty=1, unit_price=9523.81,
                                   restock=a_kept == "return"),
                     rr.ReturnLine(order_item_id="D66-B", product_id="PB", return_qty=1, unit_price=9523.81)]
            st["proposed"], overlapped, _ = cap(lines)
            st["queued"] = auto == "off" or overlapped
            if st["queued"]:
                db.shopify_refund_review.insert_one({
                    "review_id": "V-D66", "shopify_refund_id": "RF-D66", "order_id": "D66", "store_id": "S1",
                    "return_id": "RS-D66", "goods_back_at": None,
                    "proposed_restock": [ln.model_dump() for ln in st["proposed"]]})
            else:
                post(at)
        elif door in ("confirm", "blocked"):
            if st["queued"] and not st["posted"]:
                post(at, blocked=door == "blocked")
        elif door in ("retry", "retryfail") and st["posted"]:
            # returns.retry_restock: _restock_booked, then the doc stamped
            # whatever it booked (restock_applied False when nothing was).
            monkeypatch.setattr(sr, "raise_stock_in_task", lambda *a, **k: {
                "applied": door == "retry", "restocked": [], "restock_stock_ids": []})
            res = sr._restock_booked(order(), cap(st["proposed"])[0], "RF-D66", lambda _l: {}) or {"applied": True}
            db.returns.update_one({"return_id": "RS-D66"}, {"$set": {
                "restock_applied": bool(res.get("applied")), "restock_completed_at": at}})
        elif door == "goods" and st["queued"]:  # the REAL Goods back door
            res = _real_goods_back(db, monkeypatch, sr, rr, at)("V-D66")
            st["pressed"] = st["pressed"] or any(b["order_item_id"] == "D66-A" for b in res["booked_lines"])

    closed = []
    for door in doors.split():
        st["day"] += 1
        run(door, f"2026-11-{st['day']:02d}T05:00:00+00:00")
        to = f"2026-11-{st['day']:02d}"
        closed.append((to, customer_return_adjustments(db, {}, from_date="2026-11-01", to_date=to)))
    out = customer_return_adjustments(db, {}, by="category")
    a_back = a_kept == "return" or st["pressed"]
    assert out.get("FRAME", {}).get("cogs_reversal", 0.0) == (6000.0 if a_back else 0.0)
    assert out["SUNGLASS"]["cogs_reversal"] == 6000.0, "B's cost comes back exactly once"
    for to, then in closed:  # D64 b: a closed day is never changed after the fact
        assert customer_return_adjustments(db, {}, from_date="2026-11-01", to_date=to) == then, to


def test_d66_the_counter_never_takes_back_a_piece_an_imported_note_already_gave_back(db, monkeypatch):
    """An imported RET-HIST note's goods_lines are what the P&L gives cost
    back for, so the counter's returnable count (the one every door reads)
    counts them too: on a partly refunded imported order the counter can no
    longer take back (refund and give cost back for) the same piece again."""
    from api.routers import returns as rr
    from api.routers.finance._shared import customer_return_adjustments

    monkeypatch.setattr(rr, "_orders_coll", lambda: _Positional(db.orders))
    monkeypatch.setattr(rr, "_returns_coll", lambda: db.returns)
    db.orders.insert_one(_historical("HC", status="PARTIALLY_REFUNDED"))  # 2 pieces of HC-L1
    db.returns.insert_one(_hist_note("HC", "RHC", "2026-11-03T05:00:00+00:00", 952.38, 47.62,
                                     goods_lines=_GOODS("HC")))

    def counter(n, at):  # the counter door's own check, then its atomic claim
        line = db.orders.find_one({"order_id": "HC"})["items"][0]
        if rr._line_purchased_qty(line) - rr._units_already_back("HC", line)[0] < 1 \
                or not rr._claim_returnable_qty("HC", line, 1.0):
            return False
        db.returns.insert_one({"return_id": f"RC-HC{n}", "order_id": "HC", "store_id": "S1",
                               "status": "COMPLETED", "created_at": at,
                               "gst_breakup": {"gross": 1000.0, "taxable": 952.38, "tax": 47.62},
                               "items": [{"order_item_id": "HC-L1", "product_id": "PH", "return_qty": 1.0,
                                          "unit_price": 952.38, "condition": "GOOD"}]})
        return True

    assert counter(1, "2026-11-05T05:00:00+00:00")  # the piece Shopify never refunded
    assert not counter(2, "2026-11-06T05:00:00+00:00")  # the imported note already took the other back
    # Two pieces came back in all: two costs (the sale's 60% estimate each).
    assert customer_return_adjustments(db, {})["S1"]["cogs_reversal"] == round(2 * 0.6 * 952.38, 2)


def _real_goods_back(db, monkeypatch, sr, rr, at):
    """The REAL Goods back door (shopify_refund.goods_back), pressed at `at`:
    the order read from this db, the stock-in task saved."""
    from datetime import timezone as _tz

    class _At(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat(at).astimezone(tz or _tz.utc)

    monkeypatch.setattr(sr, "datetime", _At)
    monkeypatch.setattr(rr, "_load_order_for_restock",
                        lambda oid: db.orders.find_one({"order_id": oid}, {"_id": 0}))
    monkeypatch.setattr(sr, "raise_stock_in_task", lambda *a, **k: {
        "applied": True, "restocked": [], "restock_stock_ids": [], "stock_in_task": "T"})
    return lambda review_id: sr.goods_back(db, db.shopify_refund_review.find_one({"review_id": review_id}),
                                           user_id="u")


def test_d64_b_a_goods_back_unit_on_a_line_the_confirm_also_lists_is_dated_at_the_press(db, monkeypatch):
    """Codex/Claude review of 34048de7: one Shopify refund lists order line L
    twice (no_restock 1, cancel 1). AUTO off. The counter takes one piece of
    L back, the confirm then books nothing (the cap), and the days to the
    confirm are closed. Goods back later books the other piece: its cost
    comes back on the press day, never inside the closed days."""
    from api.routers import returns as rr
    from api.routers.finance._shared import customer_return_adjustments
    from api.services import shopify_refund as sr

    monkeypatch.setattr(rr, "_orders_coll", lambda: _Positional(db.orders))
    monkeypatch.setattr(rr, "_returns_coll", lambda: db.returns)
    db.orders.insert_one(_historical("SL", items=[
        {"item_id": "SL-L", "product_id": "PL", "item_type": "FRAME", "quantity": 2, "unit_price": 10000.0,
         "item_total": 20000.0, "taxable_value": 19047.62, "gst_rate": 5.0, "cost_at_sale": 6000.0}]))
    money = {"gross": 10000.0, "taxable": 9523.81, "tax": 476.19}

    def order():
        return db.orders.find_one({"order_id": "SL"}, {"_id": 0})

    def cap(lines):
        return sr._cap_restock_to_returnable(lines, order(), "RF-SL")[0]

    # Day 2, the webhook (AUTO off): queued with the capped proposal.
    proposed = cap([rr.ReturnLine(order_item_id="SL-L", product_id="PL", return_qty=1, unit_price=9523.81,
                                  restock=False),
                    rr.ReturnLine(order_item_id="SL-L", product_id="PL", return_qty=1, unit_price=9523.81)])
    assert [(ln.return_qty, ln.restock) for ln in proposed] == [(1, False), (1, True)]
    db.shopify_refund_review.insert_one({
        "review_id": "V-SL", "shopify_refund_id": "RF-SL", "order_id": "SL", "store_id": "S1",
        "return_id": "RS-SL", "goods_back_at": None, "proposed_restock": [ln.model_dump() for ln in proposed]})
    # Day 3, the counter takes one piece of L back.
    line = order()["items"][0]
    assert rr._line_purchased_qty(line) - rr._units_already_back("SL", line)[0] >= 1
    assert rr._claim_returnable_qty("SL", line, 1.0)
    db.returns.insert_one({"return_id": "RC-SL", "order_id": "SL", "store_id": "S1", "status": "COMPLETED",
                           "created_at": "2026-11-03T05:00:00+00:00", "gst_breakup": money,
                           "items": [{"order_item_id": "SL-L", "product_id": "PL", "return_qty": 1.0,
                                      "unit_price": 9523.81, "condition": "GOOD"}]})
    # Day 4, the confirm: re-capped, booked through _restock_booked (nothing
    # left to book), the doc keeps the webhook's lines.
    monkeypatch.setattr(sr, "raise_stock_in_task", lambda *a, **k: {
        "applied": True, "restocked": [], "restock_stock_ids": []})
    assert sr._restock_booked(order(), cap(proposed), "RF-SL", lambda _l: {})["applied"]
    assert float((order()["items"][0].get("restocked_refunds") or {}).get("RF-SL") or 0) == 0.0
    db.returns.insert_one({"return_id": "RS-SL", "order_id": "SL", "store_id": "S1", "status": "COMPLETED",
                           "shopify_refund_id": "RF-SL", "created_at": "2026-11-04T05:00:00+00:00",
                           "restock_applied": True, "items": [ln.model_dump() for ln in proposed],
                           "gst_breakup": {k: 2 * v for k, v in money.items()}})
    closed = customer_return_adjustments(db, {}, from_date="2026-11-01", to_date="2026-11-05")
    assert closed["S1"]["cogs_reversal"] == 6000.0  # the counter's piece only
    # Day 6, Goods back books the other piece.
    res = _real_goods_back(db, monkeypatch, sr, rr, "2026-11-06T05:00:00+00:00")("V-SL")
    assert res["status"] == "stock_in", res
    assert float(order()["items"][0]["restocked_refunds"]["RF-SL"]) == 1.0
    # The closed days never change; the press's piece lands on its own day.
    assert customer_return_adjustments(db, {}, from_date="2026-11-01", to_date="2026-11-05") == closed
    assert customer_return_adjustments(db, {}, from_date="2026-11-06", to_date="2026-11-06")["S1"][
        "cogs_reversal"] == 6000.0
    assert customer_return_adjustments(db, {})["S1"]["cogs_reversal"] == 2 * 6000.0  # two pieces, once each


def _import_refund(db, order, refund_id, line_item_id, at="2026-11-08T05:00:00+00:00"):
    from api.services import shopify_ingest

    shopify_ingest._book_historical_refund_credit_notes(db, {
        "id": order["shopify_order_id"], "financial_status": "partially_refunded", "refunds": [
            {"id": refund_id, "processed_at": at,
             "refund_line_items": [{"line_item_id": line_item_id, "quantity": 1, "subtotal": 952.38,
                                    "total_tax": 47.62}],
             "transactions": [{"kind": "refund", "status": "success", "amount": "1000.00"}]}]}, order)


def _imported_two_piece(db, oid):
    order = {**_historical(oid, items=[
        {"item_id": f"{oid}-L1", "product_id": "PI", "shopify_line_item_id": f"LI-{oid}", "quantity": 2,
         "unit_price": 1000.0, "item_total": 2000.0, "taxable_value": 1904.76, "tax_amount": 95.24,
         "gst_rate": 5.0, "cost_at_sale": 600.0}]), "shopify_order_id": f"SH-{oid}"}
    db.orders.insert_one(dict(order))
    return order


def _counter_claim(db, rr, oid, n, at, precheck=True):
    line = db.orders.find_one({"order_id": oid})["items"][0]
    if precheck and rr._line_purchased_qty(line) - rr._units_already_back(oid, line)[0] < 1:
        return False
    if not rr._claim_returnable_qty(oid, line, 1.0):
        return False
    db.returns.insert_one({"return_id": f"RC-{oid}{n}", "order_id": oid, "store_id": "S1", "status": "COMPLETED",
                           "created_at": at, "gst_breakup": {"gross": 1000.0, "taxable": 952.38, "tax": 47.62},
                           "items": [{"order_item_id": f"{oid}-L1", "product_id": "PI", "return_qty": 1.0,
                                      "unit_price": 952.38, "condition": "GOOD"}]})
    return True


def test_d66_a_re_import_never_gives_back_cost_for_a_piece_the_counter_already_took_back(db, monkeypatch):
    """Both pieces of an imported order went back at the counter; Shopify
    then refunded one of them too, its webhook lost, and the import was run
    again. The re-import's credit note is booked (the money is the GST
    note's), but it brought no goods back: each piece's cost comes back once."""
    from api.routers import returns as rr

    monkeypatch.setattr(rr, "_orders_coll", lambda: _Positional(db.orders))
    monkeypatch.setattr(rr, "_returns_coll", lambda: db.returns)
    order = _imported_two_piece(db, "RI")
    assert _counter_claim(db, rr, "RI", 1, "2026-11-03T05:00:00+00:00")
    assert _counter_claim(db, rr, "RI", 2, "2026-11-04T05:00:00+00:00")
    _import_refund(db, order, "RF-RI", "LI-RI")
    note = db.returns.find_one({"shopify_refund_id": "RF-RI"}, {"_id": 0})
    assert note["gst_breakup"]["taxable"] == 952.38  # the GST note is booked as before
    assert not note.get("goods_lines")
    assert _pnl()["returns_cogs_reversal"] == 2 * 600.0  # two pieces, once each


def test_d66_the_imported_note_books_its_piece_so_two_counter_returns_at_once_cannot_both_take_the_last(
        db, monkeypatch):
    """The import books the piece its note brought back on the order line (the
    counter's own atomic claim, with the refund's mark), so the atomic claim --
    the only guard two counter returns running at the same moment both pass
    the pre-check of -- sees it."""
    from api.routers import returns as rr

    monkeypatch.setattr(rr, "_orders_coll", lambda: _Positional(db.orders))
    monkeypatch.setattr(rr, "_returns_coll", lambda: db.returns)
    order = _imported_two_piece(db, "RJ")
    _import_refund(db, order, "RF-RJ", "LI-RJ")
    line = db.orders.find_one({"order_id": "RJ"})["items"][0]
    assert line.get("returned_qty") == 1.0 and line["restocked_refunds"]["RF-RJ"] == 1.0
    # Both pass the pre-check before either claims (the race), then claim.
    assert rr._line_purchased_qty(line) - rr._units_already_back("RJ", line)[0] == 1.0
    assert _counter_claim(db, rr, "RJ", 1, "2026-11-09T05:00:00+00:00", precheck=False)
    assert not _counter_claim(db, rr, "RJ", 2, "2026-11-09T05:00:00+00:00", precheck=False)
    assert _pnl()["returns_cogs_reversal"] == 2 * 600.0


# --------------------------------------------------------------------------
# Codex round 1 on 3aa291d5 (corrections A-D)
# --------------------------------------------------------------------------


def _two_lines_one_product(db, costs, named=True):
    """Two pieces of ONE product, one on each order line, at different costs."""
    items = [{"item_id": f"L{i}", "product_id": "P1", "quantity": 1, "unit_price": 900.0,
              "item_total": 900.0, "taxable_value": 900.0, "gst_rate": 0.0, "cost_at_sale": c,
              **({"stock_id": f"U{i}"} if named else {})} for i, c in enumerate(costs)]
    db.orders.insert_one({"order_id": "O2", "store_id": "S1", "status": "DELIVERED", "payment_status": "PAID",
                          "created_at": datetime(2026, 11, 4, 5, 0), "grand_total": 1800.0, "tax_amount": 0.0,
                          "items": items})
    prefix = "U" if named else "M"
    db.stock_units.insert_many([{"stock_id": f"{prefix}{i}", "product_id": "P1"} for i in range(2)])
    return {"return_id": "R2", "order_id": "O2", "store_id": "S1", "status": "COMPLETED",
            "created_at": "2026-11-05T05:00:00+00:00", "restock_applied": True,
            "restock_stock_ids": [f"{prefix}{i}" for i in (1, 0)],
            "items": [{"order_item_id": f"L{i}", "product_id": "P1", "return_qty": 1.0,
                       "condition": "GOOD", "restock": True} for i in range(2)],
            "gst_breakup": {"gross": 1800.0, "taxable": 1800.0, "tax": 0.0}}


@pytest.mark.parametrize("costs", [[500.0, 900.0], [900.0, 500.0]])
@pytest.mark.parametrize("named", [True, False])
def test_review_a_two_pieces_of_one_product_each_give_back_their_own_line_cost(db, costs, named):
    """Codex A: both pieces of one product returned together gave back the
    FIRST line's cost twice (1000 or 1800, not 1400). A unit its order line
    names gives back that line's cost; a unit found only by its product takes
    a line with room left, each line at most its own pieces."""
    db.returns.insert_one(_two_lines_one_product(db, costs, named))
    assert _pnl()["returns_cogs_reversal"] == 1400.0
    assert _by_store()["S1"]["cogs"] == 0.0


def test_review_b_a_retried_credit_with_another_shop_or_receipt_is_refused(ap):
    d, cli = ap
    d.stores.insert_one({"store_id": "S2", "store_code": "BV-S2"})
    body = {"amount": 5.0, "date": "2026-11-04", "reason": "scheme", "cn_type": "SCHEME_CN",
            "store_id": "S1", "request_id": "req-b11-shop"}
    first = cli.post("/vendors/V1/debit-notes", json=body)
    assert first.status_code == 201, first.text
    moved = cli.post("/vendors/V1/debit-notes", json={**body, "store_id": "S2"})
    assert moved.status_code == 409, moved.text  # never the S1 note passed off as an S2 save
    receipt = cli.post("/vendors/V1/debit-notes", json={**body, "grn_id": "GRN-NONE"})
    assert receipt.status_code == 404, receipt.text  # as a new note naming it
    d.grns.insert_one({"grn_id": "GRN-1", "vendor_id": "V1", "store_id": "S1"})
    other = cli.post("/vendors/V1/debit-notes", json={**body, "grn_id": "GRN-1"})
    assert other.status_code == 409, other.text
    assert cli.post("/vendors/V1/debit-notes", json=body).json()["debit_note_id"] == first.json()["debit_note_id"]
    assert d.vendor_debit_notes.count_documents({}) == 1


def test_review_b_a_retried_payment_with_another_shop_or_mode_is_refused(ap):
    d, cli = ap
    d.stores.insert_one({"store_id": "S2", "store_code": "BV-S2"})
    body = {"amount": 50.0, "payment_date": "2026-11-04", "mode": "BANK", "store_id": "S1",
            "reference": "UTR1", "request_id": "req-b11-pay1"}
    first = cli.post("/vendors/V1/payments", json=body)
    assert first.status_code == 201, first.text
    assert cli.post("/vendors/V1/payments", json={**body, "store_id": "S2"}).status_code == 409
    assert cli.post("/vendors/V1/payments", json={**body, "mode": "CASH"}).status_code == 409
    assert cli.post("/vendors/V1/payments", json=body).json()["payment_id"] == first.json()["payment_id"]
    assert d.vendor_payments.count_documents({}) == 1


def test_review_b_no_request_id_write_without_its_unique_index(ap, monkeypatch):
    """Two copies of one request at once could both save when the unique
    index could not be built: a 503 now, nothing written."""
    d, cli = ap

    def broken(self, *_a, **_k):
        raise RuntimeError("index build refused")

    monkeypatch.setattr(mongomock.collection.Collection, "create_index", broken)
    assert _credit(cli, "req-b11-noidx").status_code == 503
    assert d.vendor_debit_notes.count_documents({}) == 0


@pytest.mark.parametrize("coll", ["vendor_bills", "returns"])
def test_review_c_an_unreadable_pnl_leg_is_unavailable_never_zero(db, monkeypatch, coll):
    """Codex C: an unreadable supplier-bill or returns read made the P&L a
    200 with those legs read as zero."""
    from fastapi import HTTPException

    _sale(db)
    db.returns.insert_one(_ret("R1", "2026-11-04T06:00:00+00:00"))
    db.vendor_bills.insert_one(_bill("B1"))
    real = mongomock.collection.Collection.find

    def find(self, *a, **k):
        if self.name == coll:
            raise RuntimeError(f"{coll} unavailable")
        return real(self, *a, **k)

    monkeypatch.setattr(mongomock.collection.Collection, "find", find)
    # (By category reads no supplier bills: its rows are product categories.)
    for read in (_pnl, _by_store) + ((_by_category,) if coll == "returns" else ()):
        with pytest.raises(HTTPException) as err:
            read()
        assert err.value.status_code == 503


def _failing_returns_insert(monkeypatch, lost_ack):
    real = mongomock.collection.Collection.insert_one
    seen = []

    def insert_one(self, doc, *a, **k):
        if self.name == "returns" and str(doc.get("return_id", "")).startswith("RET-HIST-") and not seen:
            seen.append(doc["return_id"])
            if lost_ack:
                real(self, doc, *a, **k)
            raise RuntimeError("returns write: no reply")
        return real(self, doc, *a, **k)

    monkeypatch.setattr(mongomock.collection.Collection, "insert_one", insert_one)
    return seen


@pytest.mark.parametrize("lost_ack", [False, True])
def test_review_d_an_imported_note_whose_return_record_did_not_land_is_failed_and_healed(db, monkeypatch, lost_ack):
    """Codex D: the RET-HIST insert failed (or landed with its reply lost),
    the importer released the booking anyway and said 'booked', and every
    re-run said 'duplicate' without repairing it. The record is now the
    refund's CLAIM, written first (PR #1423 review F-1423-G): one that did
    not land books nothing and is reported failed, and the next run books it
    whole; one that landed with its reply lost is read back and the run goes
    on. Either way one note, one booking, each piece's cost once."""
    from api.routers import returns as rr
    from api.services import shopify_ingest

    monkeypatch.setattr(rr, "_orders_coll", lambda: _Positional(db.orders))
    monkeypatch.setattr(rr, "_returns_coll", lambda: db.returns)
    order = _imported_two_piece(db, "RD")
    seen = _failing_returns_insert(monkeypatch, lost_ack)
    payload = {"id": order["shopify_order_id"], "financial_status": "partially_refunded", "refunds": [
        {"id": "RF-RD", "processed_at": "2026-11-08T05:00:00+00:00",
         "refund_line_items": [{"line_item_id": "LI-RD", "quantity": 1, "subtotal": 952.38, "total_tax": 47.62}],
         "transactions": [{"kind": "refund", "status": "success", "amount": "1000.00"}]}]}
    first = shopify_ingest._book_historical_refund_credit_notes(db, payload, order)
    assert seen
    assert (first["credit_notes"], first["cn_failed"]) == ((1, 0) if lost_ack else (0, 1))
    line = db.orders.find_one({"order_id": "RD"})["items"][0]
    # Nothing is half-booked: the claim, the piece and the ledger row, or none.
    booked = 1 if lost_ack else 0
    assert line.get("returned_qty", 0) == booked and bool(line.get("restocked_refunds")) == bool(booked)
    assert db.credit_note_ledger.count_documents({"shopify_refund_id": "RF-RD"}) == booked
    again = shopify_ingest._book_historical_refund_credit_notes(db, payload, order)
    assert (again["credit_notes"], again["cn_failed"], again["duplicate_refunds"]) == (
        (0, 0, 1) if lost_ack else (1, 0, 0))
    shopify_ingest._book_historical_refund_credit_notes(db, payload, order)  # healthy: nothing more
    notes = list(db.returns.find({"shopify_refund_id": "RF-RD"}))
    assert len(notes) == 1 and notes[0]["goods_lines"][0]["return_qty"] == 1.0
    assert db.credit_note_ledger.count_documents({"shopify_refund_id": "RF-RD"}) == 1
    assert db.orders.find_one({"order_id": "RD"})["items"][0]["returned_qty"] == 1.0
    # The counter takes the other piece, never a third.
    assert _counter_claim(db, rr, "RD", 1, "2026-11-09T05:00:00+00:00")
    assert not _counter_claim(db, rr, "RD", 2, "2026-11-09T05:00:00+00:00")
    pnl = _pnl()
    assert pnl["returns_cogs_reversal"] == 2 * 600.0 and pnl["returns_taxable"] == 2 * 952.38


@pytest.mark.parametrize("coll", ["orders", "vendor_payments"])
def test_l3_22_an_unreadable_book_is_unavailable_never_every_line_unmatched(monkeypatch, coll):
    """A read failure of the order receipts (or supplier payments) made the
    import a 200 with every bank line UNMATCHED, saved for review as if
    nothing in the books matched: now a 503 and nothing saved."""
    from fastapi import HTTPException

    d = mongomock.MongoClient()[f"b11_{uuid.uuid4().hex[:8]}"]
    d.orders.insert_one({"order_id": "O-B", "store_id": "S1", "created_at": datetime(2026, 11, 4),
                         "payments": [{"payment_id": "P-B", "method": "UPI", "amount": 100.0,
                                       "received_at": "2026-11-04T06:00:00+00:00"}]})
    real = mongomock.collection.Collection.find

    def find(self, *a, **k):
        if self.name == coll:
            raise RuntimeError(f"{coll} unavailable")
        return real(self, *a, **k)

    monkeypatch.setattr(mongomock.collection.Collection, "find", find)
    with pytest.raises(HTTPException) as err:
        _import(d, 100, monkeypatch)
    assert err.value.status_code == 503
    assert d.bank_statements.count_documents({}) == 0


# --------------------------------------------------------------------------
# Codex round 2 (PR-1423-round2.md): R2-A the importer without its unique
# index, R2-B a bank statement that was not saved.
# --------------------------------------------------------------------------

_RD_REFUND = {"id": "RF-RD", "processed_at": "2026-11-08T05:00:00+00:00",
              "refund_line_items": [{"line_item_id": "LI-RD", "quantity": 1, "subtotal": 952.38,
                                     "total_tax": 47.62}],
              "transactions": [{"kind": "refund", "status": "success", "amount": "1000.00"}]}


def _importer(db, monkeypatch):
    from api.routers import returns as rr
    from api.services import shopify_ingest

    monkeypatch.setattr(rr, "_orders_coll", lambda: _Positional(db.orders))
    monkeypatch.setattr(rr, "_returns_coll", lambda: db.returns)
    return shopify_ingest


def test_r2_a_two_import_runs_without_the_unique_index_book_one_ledger_row(db, monkeypatch):
    """Codex R2-A: with the historical-ref unique index missing (its build
    failed, logged and skipped), two import runs that had both passed the
    "is it booked" read each inserted a ledger row: Rs 1,800 and twice the
    GST for one Rs 900 refund. The second run is started here from inside the
    first run's ledger insert -- after its read, before its row lands -- which
    is exactly that interleaving. Now the row is insert-once on its own _id."""
    shopify_ingest = _importer(db, monkeypatch)
    order = _imported_two_piece(db, "RD")
    payload = {"id": order["shopify_order_id"], "financial_status": "partially_refunded",
               "refunds": [dict(_RD_REFUND)]}
    real_insert = mongomock.collection.Collection.insert_one
    inner = []

    def no_index(self, *a, **k):
        if self.name == "credit_note_ledger":
            raise RuntimeError("unique index cannot be built")
        return None

    def insert_one(self, doc, *a, **k):
        if self.name == "credit_note_ledger" and not inner:
            inner.append(None)  # the other run: read done, nothing stored yet
            inner[0] = shopify_ingest._book_historical_refund_credit_notes(db, payload, order)
        return real_insert(self, doc, *a, **k)

    monkeypatch.setattr(mongomock.collection.Collection, "create_index", no_index)
    monkeypatch.setattr(mongomock.collection.Collection, "insert_one", insert_one)
    outer = shopify_ingest._book_historical_refund_credit_notes(db, payload, order)
    assert inner and inner[0]["credit_notes"] == 1
    rows = list(db.credit_note_ledger.find({"shopify_refund_id": "RF-RD"}))
    assert len(rows) == 1, [r["_id"] for r in rows]
    assert (rows[0]["gross_refund"], rows[0]["tax"]) == (1000.0, 47.62)
    assert rows[0]["_id"] == rows[0]["ref"] == "SHOPIFY-HIST-REFUND-RF-RD"
    # The run that lost the insert is a duplicate: not booked, not failed.
    assert (outer["credit_notes"], outer["cn_failed"], outer["duplicate_refunds"]) == (0, 0, 1)
    assert db.returns.count_documents({"shopify_refund_id": "RF-RD"}) == 1
    assert db.orders.find_one({"order_id": "RD"})["items"][0]["returned_qty"] == 1.0
    pnl = _pnl()
    assert pnl["returns_taxable"] == 952.38 and pnl["returns_tax"] == 47.62


def test_r2_a_an_unreadable_booked_check_is_failed_never_a_second_note(db, monkeypatch):
    """The "is it booked" read failing was taken as "not booked": over a note
    an older import stored (a random _id, no index) the re-import booked a
    second ledger row. No answer is now a failed refund the next run heals."""
    shopify_ingest = _importer(db, monkeypatch)

    def no_index(self, *a, **k):
        # The ledger's index only: without the returns claim index the import
        # books nothing at all (test_import_refund_one_claim.py).
        if self.name == "credit_note_ledger":
            raise RuntimeError("unique index cannot be built")
        return None

    monkeypatch.setattr(mongomock.collection.Collection, "create_index", no_index)
    order = _imported_two_piece(db, "RD")
    payload = {"id": order["shopify_order_id"], "financial_status": "partially_refunded",
               "refunds": [dict(_RD_REFUND)]}
    first = shopify_ingest._book_historical_refund_credit_notes(db, payload, order)
    assert first["credit_notes"] == 1
    # As an older import stored it: the same row under a random _id.
    old = db.credit_note_ledger.find_one({"shopify_refund_id": "RF-RD"})
    db.credit_note_ledger.delete_one({"_id": old["_id"]})
    db.credit_note_ledger.insert_one({**old, "_id": uuid.uuid4().hex})
    real = mongomock.collection.Collection.find_one
    down = [True]

    def find_one(self, *a, **k):
        if down[0] and self.name in ("returns", "credit_note_ledger", "shopify_refund_review"):
            raise RuntimeError(f"{self.name} unavailable")
        return real(self, *a, **k)

    monkeypatch.setattr(mongomock.collection.Collection, "find_one", find_one)
    again = shopify_ingest._book_historical_refund_credit_notes(db, payload, order)
    assert (again["credit_notes"], again["cn_failed"], again["cn_failed_refund_ids"]) == (0, 1, ["RF-RD"])
    down[0] = False
    assert db.credit_note_ledger.count_documents({"shopify_refund_id": "RF-RD"}) == 1
    healthy = shopify_ingest._book_historical_refund_credit_notes(db, payload, order)
    assert (healthy["credit_notes"], healthy["cn_failed"], healthy["duplicate_refunds"]) == (0, 0, 1)
    assert db.credit_note_ledger.count_documents({"shopify_refund_id": "RF-RD"}) == 1
    assert db.orders.find_one({"order_id": "RD"})["items"][0]["returned_qty"] == 1.0


def test_r2_a_a_whole_order_note_whose_covered_stamp_did_not_land_is_failed_and_finished(db, monkeypatch):
    """A fully refunded order with two amount-only refunds books one
    whole-order note and stamps both refund ids as covered. The second stamp
    not landing (a crash between the two writes) read as a complete run, and
    every re-run left that refund unstamped for good -- its stamped sibling
    made the run a 'duplicate'. Now it is reported failed and the next run
    stamps it, with no second note."""
    shopify_ingest = _importer(db, monkeypatch)
    order = _imported_two_piece(db, "WO")
    payload = {"id": order["shopify_order_id"], "financial_status": "refunded", "refunds": [
        {"id": rid, "processed_at": "2026-11-08T05:00:00+00:00",
         "transactions": [{"kind": "refund", "status": "success", "amount": "1000.00"}]}
        for rid in ("RF-WO-A", "RF-WO-B")]}
    real = mongomock.collection.Collection.insert_one
    seen = []

    def insert_one(self, doc, *a, **k):
        if self.name == "returns" and doc.get("return_id") == "RET-HIST-RF-WO-B" and not seen:
            seen.append(1)
            raise RuntimeError("returns write refused")
        return real(self, doc, *a, **k)

    monkeypatch.setattr(mongomock.collection.Collection, "insert_one", insert_one)
    first = shopify_ingest._book_historical_refund_credit_notes(db, payload, order)
    assert seen and first["credit_notes"] == 1
    assert (first["cn_failed"], first["cn_failed_refund_ids"]) == (1, ["RF-WO-B"])
    assert db.returns.find_one({"shopify_refund_id": "RF-WO-B"}) is None
    again = shopify_ingest._book_historical_refund_credit_notes(db, payload, order)
    assert (again["credit_notes"], again["cn_failed"], again["unmapped_refunds"]) == (0, 0, 0)
    stamp = db.returns.find_one({"shopify_refund_id": "RF-WO-B"})
    assert stamp and stamp["covered_by_ref"] == f"SHOPIFY-HIST-REFUND-orderfull:{order['shopify_order_id']}"
    # One whole-order note, never one more for the refund finished late.
    notes = list(db.credit_note_ledger.find({}))
    assert len(notes) == 1 and notes[0]["gross_refund"] == 2000.0
    third = shopify_ingest._book_historical_refund_credit_notes(db, payload, order)
    assert (third["credit_notes"], third["cn_failed"]) == (0, 0)
    assert db.credit_note_ledger.count_documents({}) == 1 and db.returns.count_documents({}) == 3


def _upload(d, monkeypatch, amount=100, **kw):
    from starlette.datastructures import UploadFile

    monkeypatch.setattr(bank, "_get_db", lambda: d)
    csv = f"Date,Description,Debit,Credit,Balance\n2026-11-04,NEFT IN,0,{amount},5000\n"
    args = {"store_id": "S1", "account_name": "B", **kw}
    return asyncio.run(bank.import_bank_statement(
        file=UploadFile(filename="s.csv", file=io.BytesIO(csv.encode())), current_user=SU, **args))


def _bank_insert_fault(monkeypatch, lands, times=1):
    real = mongomock.collection.Collection.insert_one
    seen = []

    def insert_one(self, doc, *a, **k):
        if self.name == "bank_statements" and len(seen) < times:
            seen.append(doc["statement_id"])
            if lands:
                real(self, doc, *a, **k)
            raise RuntimeError("bank_statements write: no reply")
        return real(self, doc, *a, **k)

    monkeypatch.setattr(mongomock.collection.Collection, "insert_one", insert_one)
    return seen


def test_r2_b_a_statement_that_was_not_saved_is_never_answered_as_saved(monkeypatch):
    """Codex R2-B: the save was refused and the import still answered 200
    with a statement_id nothing was stored under (its GET a 404)."""
    from fastapi import HTTPException

    d = mongomock.MongoClient()[f"b11_{uuid.uuid4().hex[:8]}"]
    seen = _bank_insert_fault(monkeypatch, lands=False)
    with pytest.raises(HTTPException) as err:
        _upload(d, monkeypatch)
    assert seen and err.value.status_code == 503 and err.value.detail == bank._NOT_SAVED
    assert d.bank_statements.count_documents({}) == 0
    # The retry the message asks for saves it, once.
    out = _upload(d, monkeypatch)
    assert d.bank_statements.count_documents({}) == 1
    got = asyncio.run(bank.get_bank_statement(out["statement_id"], current_user=SU))
    assert got["statement_id"] == out["statement_id"] and got["rows"] == out["rows"]


def test_r2_b_a_saved_statement_whose_reply_was_lost_is_answered_as_saved(monkeypatch):
    """The other half: the save landed and only its reply was lost. That is a
    saved statement (never a 'not saved' the accountant uploads again)."""
    d = mongomock.MongoClient()[f"b11_{uuid.uuid4().hex[:8]}"]
    seen = _bank_insert_fault(monkeypatch, lands=True)
    out = _upload(d, monkeypatch)
    assert seen == [out["statement_id"]] and d.bank_statements.count_documents({}) == 1
    assert d.bank_statements.find_one({"statement_id": out["statement_id"]})["rows"] == out["rows"]


def test_r2_b_a_save_that_cannot_be_confirmed_says_so(monkeypatch):
    """Neither the save nor the read back answered: unknown, said plainly --
    never 200, never 'not saved'."""
    from fastapi import HTTPException

    d = mongomock.MongoClient()[f"b11_{uuid.uuid4().hex[:8]}"]
    _bank_insert_fault(monkeypatch, lands=True)

    def find_one(self, *a, **k):
        raise RuntimeError("bank_statements unavailable")

    monkeypatch.setattr(mongomock.collection.Collection, "find_one", find_one)
    with pytest.raises(HTTPException) as err:
        _upload(d, monkeypatch)
    assert err.value.status_code == 503 and err.value.detail == bank._SAVE_UNKNOWN


def test_r2_b_a_retry_with_its_request_id_saves_one_statement(monkeypatch):
    """request_id: the retry after a lost reply (or an unconfirmed save)
    answers with the statement already saved; the same id with another file,
    shop or account is refused; two copies at once save one."""
    from fastapi import HTTPException

    d = mongomock.MongoClient()[f"b11_{uuid.uuid4().hex[:8]}"]
    seen = _bank_insert_fault(monkeypatch, lands=True)
    first = _upload(d, monkeypatch, request_id="REQ-1")  # landed, reply lost: read back
    again = _upload(d, monkeypatch, request_id="REQ-1")
    assert seen and again == first and d.bank_statements.count_documents({}) == 1
    for changed in ({"amount": 250}, {"account_name": "Other"}):
        with pytest.raises(HTTPException) as err:
            _upload(d, monkeypatch, request_id="REQ-1", **changed)
        assert err.value.status_code == 409, changed
    assert d.bank_statements.count_documents({}) == 1
    # Decision D132: the key is (shop, request_id). Another shop's accountant
    # whose client sends the same id saves that shop's own statement (once,
    # also on its retry) and learns nothing of the first shop's.
    other = {"user_id": "a2", "roles": ["ACCOUNTANT"], "store_ids": ["S2"], "active_store_id": "S2"}
    from starlette.datastructures import UploadFile

    def other_upload():
        return asyncio.run(bank.import_bank_statement(
            file=UploadFile(filename="s.csv", file=io.BytesIO(b"Date,Description,Debit,Credit\n2026-11-04,X,0,100\n")),
            store_id=None, account_name="B", request_id="REQ-1", current_user=other))

    theirs = other_upload()
    assert theirs["statement_id"] != first["statement_id"]
    assert other_upload()["statement_id"] == theirs["statement_id"]
    assert d.bank_statements.count_documents({}) == 2
    assert d.bank_statements.count_documents({"store_id": "S2"}) == 1
    d.bank_statements.delete_one({"store_id": "S2"})
    # The same request racing itself: the second copy runs inside the first
    # one's insert (both past the replay read) and only one is stored.
    from concurrent.futures import ThreadPoolExecutor

    real = mongomock.collection.Collection.insert_one
    twin = []

    def insert_one(self, doc, *a, **k):
        if self.name == "bank_statements" and not twin:
            twin.append(None)
            # (its own thread: a handler's event loop is already running here)
            with ThreadPoolExecutor(1) as pool:
                twin[0] = pool.submit(_upload, d, monkeypatch, request_id="REQ-2").result()
        return real(self, doc, *a, **k)

    monkeypatch.setattr(mongomock.collection.Collection, "insert_one", insert_one)
    raced = _upload(d, monkeypatch, request_id="REQ-2")
    assert twin[0] == raced and d.bank_statements.count_documents({"request_id": "REQ-2"}) == 1


def test_r2_b_no_database_or_an_unreadable_one_is_unavailable_never_empty(monkeypatch):
    """A missing database answered the import 200 (unsaved) and the list as
    'no statements'; a failed read answered the list empty and the statement
    'not found'. Each is a 503."""
    from fastapi import HTTPException

    for call in (lambda: _upload(None, monkeypatch),
                 lambda: asyncio.run(bank.list_bank_statements(store_id=None, limit=20, current_user=SU))):
        monkeypatch.setattr(bank, "_get_db", lambda: None)
        with pytest.raises(HTTPException) as err:
            call()
        assert err.value.status_code == 503
    d = mongomock.MongoClient()[f"b11_{uuid.uuid4().hex[:8]}"]
    sid = _upload(d, monkeypatch)["statement_id"]

    def down(self, *a, **k):
        raise RuntimeError("bank_statements unavailable")

    monkeypatch.setattr(mongomock.collection.Collection, "find", down)
    monkeypatch.setattr(mongomock.collection.Collection, "find_one", down)
    for call in (lambda: bank.list_bank_statements(store_id=None, limit=20, current_user=SU),
                 lambda: bank.get_bank_statement(sid, current_user=SU)):
        with pytest.raises(HTTPException) as err:
            asyncio.run(call())
        assert err.value.status_code == 503 and err.value.detail == bank._STATEMENTS_UNREADABLE


# --------------------------------------------------------------------------
# The same failure classes on the supplier-money doors (round 2 hunt): a save
# is answered only when it is stored.
# --------------------------------------------------------------------------

_PAY = {"amount": 50.0, "payment_date": "2026-11-04", "mode": "BANK", "store_id": "S1", "reference": "UTR-H"}
_DOORS = [("payments", "vendor_payments", "payment_id", _PAY),
          ("debit-notes", "vendor_debit_notes", "debit_note_id",
           {"amount": 10.0, "date": "2026-11-04", "reason": "scheme", "cn_type": "SCHEME_CN", "store_id": "S1"})]


@pytest.mark.parametrize("path,coll,_id_field,body", _DOORS)
def test_r2_hunt_no_database_is_never_a_recorded_payment_or_credit(ap, monkeypatch, path, coll, _id_field, body):
    """With no database the door answered 201 with a payment (or credit)
    nothing had stored."""
    from api.routers import vendors as vendors_pkg

    d, cli = ap
    monkeypatch.setattr(vendors_pkg, "_get_db", lambda: None)
    assert cli.post(f"/vendors/V1/{path}", json=body).status_code == 503
    assert d[coll].count_documents({}) == 0


@pytest.mark.parametrize("path,coll,id_field,body", _DOORS)
def test_r2_hunt_an_unkeyed_save_is_failed_only_when_it_is_not_stored(ap, monkeypatch, path, coll, id_field, body):
    """A request with no request_id whose save landed with its reply lost was
    answered 500 'Failed to save' -- the accountant records it again, twice
    the money. Stored is saved (201); not stored is failed (500); no answer
    either way is a 503 that says to check first."""
    d, cli = ap
    real = mongomock.collection.Collection.insert_one
    mode = ["lost_ack"]

    def insert_one(self, doc, *a, **k):
        if self.name == coll and mode[0]:
            if mode[0] == "lost_ack":
                real(self, doc, *a, **k)
            raise RuntimeError(f"{coll} write: no reply")
        return real(self, doc, *a, **k)

    monkeypatch.setattr(mongomock.collection.Collection, "insert_one", insert_one)
    saved = cli.post(f"/vendors/V1/{path}", json=body)
    assert saved.status_code == 201, saved.text
    assert [r[id_field] for r in d[coll].find({})] == [saved.json()[id_field]]
    mode[0] = "refused"
    assert cli.post(f"/vendors/V1/{path}", json=body).status_code == 500
    assert d[coll].count_documents({}) == 1
    real_find = mongomock.collection.Collection.find_one

    def find_one(self, *a, **k):
        if self.name == coll:
            raise RuntimeError(f"{coll} unavailable")
        return real_find(self, *a, **k)

    monkeypatch.setattr(mongomock.collection.Collection, "find_one", find_one)
    unknown = cli.post(f"/vendors/V1/{path}", json=body)
    assert unknown.status_code == 503 and "Could not confirm" in unknown.json()["detail"]
    assert d[coll].count_documents({}) == 1


def test_r2_hunt_a_supplier_credit_is_never_numbered_by_the_clock(ap, monkeypatch):
    """L3-27: with the counter unreadable the credit was saved under a
    time-derived reference -- the one two credits in the same second share.
    Now a 503 and nothing written; the next try gets the next number."""
    d, cli = ap
    real = mongomock.collection.Collection.find_one_and_update
    down = [True]

    def find_one_and_update(self, *a, **k):
        if self.name == "counters" and down[0]:
            raise RuntimeError("counters unavailable")
        return real(self, *a, **k)

    monkeypatch.setattr(mongomock.collection.Collection, "find_one_and_update", find_one_and_update)
    assert _credit(cli).status_code == 503
    assert d.vendor_debit_notes.count_documents({}) == 0
    down[0] = False
    ok = _credit(cli)
    assert ok.status_code == 201 and ok.json()["debit_note_number"] == "DN/BV-S1/26-27/0001"
