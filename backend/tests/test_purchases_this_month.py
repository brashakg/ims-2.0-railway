"""
IMS 2.0 -- PURCHASES THIS MONTH, ONE PAYABLE, ONE SHOP SCOPE (audit F56 + F63)
===============================================================================
Owner audit 2026-09-29, rows F56 and F63, and the owner rulings of 2026-09-28
(second set, "Reports / scope"):

  F56  No screen answers "what did we buy this month, from whom, what is
       unpaid". The same "we owe" figure reads Rs 0, Rs 1,77,896 and
       Rs 1,44,456 on different screens.
       Ruling: build ONE 'Purchases this month' report per vendor -- ordered,
       received, billed, paid, owed, next due -- with totals, a month picker and
       an export, and every figure equal to the supplier ledger.

  F63  Purchase Orders and GRN say 0 for an admin while Purchase Invoices on the
       same page lists another shop's bills; invoices ignore the chosen shop, so
       a Pune accountant would see Dhanbad's bills.
       Ruling: admins open Purchase on ALL STORES with a shop filter, every tab
       obeys it, managers and other roles keep their own shop.

THE ONE PAYABLE RULE is the supplier ledger: ap_engine.build_ledger over a
vendor's bills, payments (cash + TDS) and debit notes, read today by
GET /vendors/{id}/ledger and GET /finance/vendor-payments. The anchor test below
proves the fixture owes exactly what is written here BY HAND; every other
payable figure must then equal it.

The world: two shops, two vendors, written out by hand.

  Jharkhand Optical (V-JHK) supplies Dhanbad (BV-DHN-01)
    PO-A1   sent 2026-09-03, 3 x 1000 @ 12% GST          = 3360  (placed)
    PO-A2   DRAFT, never sent                            = 9999  (not ordered)
    PO-A3   sent, then CANCELLED                         = 4480  (not ordered)
    GRN-A1  accepted 2026-09-05, 2 of PO-A1's 3 frames   = 2 x 1000 x 1.12 = 2240
    B-PAID  bill 2026-08-01, 1500, paid in full by P0 (2026-08-05)
    B0      bill 2026-08-10, 5000, due 2026-09-09, nothing paid
    B1      bill 2026-09-06, 2240 (for GRN-A1), due 2026-10-06
    P1      1000 against B1 on 2026-09-10
    P2      500 on account (no bill) on 2026-09-15
    D1      debit note 200 against B1 on 2026-09-12
    ledger: bills 8740 - payments 3000 - debit notes 200 = OWED 5540

  Pune Lens Co (V-PUN) supplies Pune (WO-PUN-01)
    PO-B1   sent 2026-09-04, 1 x 2000 @ 12%              = 2240
    GRN-B1  accepted 2026-09-07, the 1 frame             = 2240
    B2      bill 2026-09-08, 2240 (for GRN-B1), due 2026-09-23
    ledger: OWED 2240

  All stores together owe 7780.

Contract pinned for the report (the build follows it):
  GET /api/v1/vendors/purchases-this-month?month=YYYY-MM[&store_id=]
  -> {"month", "store_id", "vendors": [{vendor_id, vendor_name, ordered,
      received, billed, paid, owed, next_due_date}], "totals": {ordered,
      received, billed, paid, owed}}
  ordered  = POs SENT in the month (drafts and cancelled orders excluded)
  received = accepted quantity x the PO line's price incl. GST, receipts
             accepted in the month
  billed / paid = the ledger's BILL / PAYMENT rows dated in the month
  owed     = the ledger balance at the month's end
  next_due_date = the earliest due date of a bill that still has money on it
  Roles: the supplier-balance readers (ADMIN, ACCOUNTANT; SUPERADMIN) -- never
  a manager, never the counter. Scope: the ONE server-side shop rule every
  Purchase tab uses (api.dependencies.resolve_store_scope).

These were strict xfails while the findings were open; the fix turned them into
plain tests. A regression raises FindingStillOpen, naming the finding.

Run: JWT_SECRET_KEY=test ENVIRONMENT=test python -m pytest
     backend/tests/test_purchases_this_month.py -q
No emoji (Windows cp1252).
"""

from __future__ import annotations

import os
import sys
import uuid

os.environ.setdefault("JWT_SECRET_KEY", "test-secret-key-for-unit-tests")
os.environ.setdefault("ENVIRONMENT", "test")
os.environ.setdefault("MONGODB_URI", "")

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import transfer_box as box  # noqa: E402

from api.routers import finance as finance_pkg  # noqa: E402
from api.routers import purchase_invoices as pinv_mod  # noqa: E402
from api.routers import purchase_recon as recon_mod  # noqa: E402
from api.routers import vendor_returns as vret_mod  # noqa: E402
from api.routers import vendors as vendors_pkg  # noqa: E402
from api.routers.auth import get_current_user  # noqa: E402

DHN = "BV-DHN-01"
PUN = "WO-PUN-01"
ONLINE = "BV-ONLINE-01"
VA = "V-JHK"
VB = "V-PUN"
SHOP_OF_VENDOR = {VA: DHN, VB: PUN}
SHOP_OF_PO = {"PO-A1": DHN, "PO-B0": PUN}

REPORT = "/vendors/purchases-this-month"


class FindingStillOpen(AssertionError):
    """The audited behaviour is still there (not a broken fixture)."""


def _open(ok: bool, message: str) -> None:
    if not ok:
        raise FindingStillOpen(message)


def _user(role: str, store: str | None, stores=()) -> dict:
    return {
        "user_id": f"u-{role.lower()}-{store or 'all'}",
        "username": role.lower(),
        "roles": [role],
        "store_ids": list(stores),
        "active_store_id": store,
    }


# A first-time admin lands on the ONLINE store (F63) -- the default the owner
# ruled out; the scope rule must still give him every shop.
ADMIN = _user("ADMIN", ONLINE)
ACCT_PUNE = _user("ACCOUNTANT", PUN, [PUN])


# ============================================================================
# Engine: the real Mongo CI runs against; mongomock only as a dev-box fallback
# ============================================================================


def _fresh_db(seed):
    from pymongo import MongoClient

    uri = (
        os.getenv("MONGODB_URL")
        or os.getenv("MONGODB_URI")
        or "mongodb://localhost:27017"
    )
    db_name = f"ims_test_purrep_{uuid.uuid4().hex[:8]}"
    try:
        client = MongoClient(uri, serverSelectionTimeoutMS=2000)
        client.server_info()
    except Exception:
        try:
            import mongomock
        except ImportError:
            pytest.skip("no Mongo and no mongomock available")
            return
        client = mongomock.MongoClient()
    db = client[db_name]
    seed(db)
    try:
        yield db
    finally:
        try:
            client.drop_database(db_name)
        except Exception:
            pass
        client.close()


@pytest.fixture(scope="module")
def mongo_db():
    yield from _fresh_db(_seed)


@pytest.fixture(scope="module")
def probe_db():
    yield from _fresh_db(_seed_probe)


class _DBProxy:
    def __init__(self, db):
        self._db = db
        self.is_connected = True

    def get_collection(self, name):
        return self._db[name]

    def __getitem__(self, name):
        return self._db[name]

    def __getattr__(self, name):
        return self._db[name]


def _seed(db) -> None:
    def ins(coll, docs):
        for d in docs:
            key = next(k for k in d if k.endswith("_id"))
            db[coll].insert_one({"_id": d[key], **d})

    ins(
        "vendors",
        [
            {"vendor_id": VA, "legal_name": "Jharkhand Optical", "trade_name": "Jharkhand Optical", "is_active": True},
            {"vendor_id": VB, "legal_name": "Pune Lens Co", "trade_name": "Pune Lens Co", "is_active": True},
        ],
    )

    def po(po_id, vendor, store, status, total, sent_at, items):
        return {
            "po_id": po_id,
            "po_number": po_id,
            "vendor_id": vendor,
            "delivery_store_id": store,
            "status": status,
            "total_amount": total,
            "sent_at": sent_at,
            # Raised two hours before it is sent (every fixture order is sent at 10:00).
            "created_at": (sent_at or "2026-09-20T10:00:00").replace("T10:00", "T08:00"),
            "items": items,
        }

    frame_a = {"product_id": "P-FRAME-A", "quantity": 3, "unit_price": 1000.0, "tax_rate": 12.0}
    frame_b = {"product_id": "P-FRAME-B", "quantity": 1, "unit_price": 2000.0, "tax_rate": 12.0}
    ins(
        "purchase_orders",
        [
            po("PO-A1", VA, DHN, "PARTIALLY_RECEIVED", 3360.0, "2026-09-03T10:00:00", [frame_a]),
            po("PO-A2", VA, DHN, "DRAFT", 9999.0, None, [dict(frame_a, quantity=9)]),
            po("PO-A3", VA, DHN, "CANCELLED", 4480.0, "2026-09-10T10:00:00", [dict(frame_a, quantity=4)]),
            po("PO-B1", VB, PUN, "RECEIVED", 2240.0, "2026-09-04T10:00:00", [frame_b]),
            # Still open, sent in July (outside every report month): Pune's row
            # on the variance and recon tabs.
            po("PO-B0", VB, PUN, "PARTIALLY_RECEIVED", 4480.0, "2026-07-10T10:00:00", [dict(frame_b, quantity=2)]),
        ],
    )

    def grn(grn_id, vendor, store, po_id, pid, qty, accepted_at):
        return {
            "grn_id": grn_id,
            "grn_number": grn_id,
            "vendor_id": vendor,
            "store_id": store,
            "po_id": po_id,
            "status": "ACCEPTED",
            "accepted_at": accepted_at,
            "created_at": accepted_at,
            "items": [
                {"product_id": pid, "received_qty": qty, "accepted_qty": qty, "rejected_qty": 0}
            ],
        }

    ins(
        "grns",
        [
            grn("GRN-A1", VA, DHN, "PO-A1", "P-FRAME-A", 2, "2026-09-05T11:00:00"),
            grn("GRN-B1", VB, PUN, "PO-B1", "P-FRAME-B", 1, "2026-09-07T11:00:00"),
        ],
    )

    def bill(bill_id, vendor, store, bill_date, due, total, status, grn_id=None, po_id=None):
        return {
            "bill_id": bill_id,
            "invoice_id": bill_id,
            "doc_type": "PURCHASE_INVOICE",
            "vendor_id": vendor,
            # Where the goods landed. Bills booked from a receipt must carry
            # the receipt's shop (the build stamps it at booking and back-fills
            # old rows from their GRN) -- F63 filters on it.
            "store_id": store,
            "bill_number": f"INV-{bill_id}",
            "invoice_number": f"INV-{bill_id}",
            "bill_date": bill_date,
            "invoice_date": bill_date,
            "due_date": due,
            "total_amount": total,
            "total": total,
            "status": status,
            "grn_id": grn_id,
            "po_id": po_id,
        }

    ins(
        "vendor_bills",
        [
            bill("B-PAID", VA, DHN, "2026-08-01", "2026-08-31", 1500.0, "PAID"),
            bill("B0", VA, DHN, "2026-08-10", "2026-09-09", 5000.0, "OUTSTANDING"),
            bill("B1", VA, DHN, "2026-09-06", "2026-10-06", 2240.0, "PARTIAL", "GRN-A1", "PO-A1"),
            bill("B2", VB, PUN, "2026-09-08", "2026-09-23", 2240.0, "OUTSTANDING", "GRN-B1", "PO-B1"),
        ],
    )

    def pay(pid, vendor, bill_id, amount, on):
        return {
            "payment_id": pid,
            "vendor_id": vendor,
            "bill_id": bill_id,
            "amount": amount,
            "tds_amount": 0.0,
            "mode": "BANK",
            "payment_date": on,
            "created_at": on + "T12:00:00",
        }

    ins(
        "vendor_payments",
        [
            pay("P0", VA, "B-PAID", 1500.0, "2026-08-05"),
            pay("P1", VA, "B1", 1000.0, "2026-09-10"),
            pay("P2", VA, None, 500.0, "2026-09-15"),
        ],
    )
    ins(
        "vendor_debit_notes",
        [
            {
                "debit_note_id": "D1",
                "debit_note_number": "DN-1",
                "vendor_id": VA,
                "bill_id": "B1",
                "amount": 200.0,
                "date": "2026-09-12",
                "reason": "one frame chipped",
            }
        ],
    )
    ins(
        "vendor_returns",
        [
            {"return_id": "R-A", "vendor_id": VA, "store_id": DHN, "status": "PENDING", "created_at": "2026-09-11T10:00:00"},
            {"return_id": "R-B", "vendor_id": VB, "store_id": PUN, "status": "PENDING", "created_at": "2026-09-12T10:00:00"},
        ],
    )


BOK = "BV-BOK-01"
V_NEW = "V-NEW"  # paid an advance, never billed
V_BX = "V-BX"  # a bill paid AFTER the month it fell due in, and one the next month
V_IST = "V-IST"  # ordered + received in the first IST hour of 1 September


def _seed_probe(db) -> None:
    """The base world plus the panel's probes (2026-10-01).

      * a valued Dhanbad -> Bokaro inter-company transfer of 3150: its MIRROR
        bill (vendor = our own sending company ENT-A) at Bokaro;
      * a Rs 1000 advance to V-NEW, a supplier with no bills;
      * Pune Lens Co pays its 2240 ON ACCOUNT (no bill named) on 20 Sep;
      * V-BX: bill BX 20 Aug due 5 Sep, paid in full 2 Sep; bill BY 1 Sep, due
        1 Sep, 700 still owed;
      * V-IST: an order sent and a receipt accepted at 01:30 / 00:30 IST on
        1 September (naive-UTC 31 August 20:00 / 19:00).

    The ledgers: VA 5540, VB 0, V-NEW -1000, V-BX 700 -> all stores owe 6240
    and have 1000 paid ahead (THE ONE 'WE OWE' RULE: never netted).
    """
    _seed(db)

    def ins(coll, *docs):
        for d in docs:
            db[coll].insert_one(dict(d))

    ins(
        "vendors",
        {"vendor_id": V_NEW, "legal_name": "New Frames Co", "trade_name": "New Frames Co"},
        {"vendor_id": V_BX, "legal_name": "Bihar Optics", "trade_name": "Bihar Optics"},
        {"vendor_id": V_IST, "legal_name": "Midnight Optics", "trade_name": "Midnight Optics"},
    )

    def bill(bill_id, vendor, store, on, due, total, **extra):
        return {
            "bill_id": bill_id, "vendor_id": vendor, "store_id": store, "bill_number": bill_id,
            "bill_date": on, "due_date": due, "total_amount": total, "total": total,
            "status": "OUTSTANDING", **extra,
        }

    ins(
        "vendor_bills",
        # transfers._book_mirror_purchase's shape: vendor = the sending company.
        bill("mbill_T1", "ENT-A", BOK, "2026-09-14", "2026-10-14", 3150.0,
             source_transfer_id="T1", from_store_id=DHN, to_store_id=BOK,
             vendor_name="Better Vision Dhanbad", auto_generated=True),
        bill("BX", V_BX, DHN, "2026-08-20", "2026-09-05", 1000.0),
        bill("BY", V_BX, DHN, "2026-09-01", "2026-09-01", 700.0),
    )

    def pay(pid, vendor, bill_id, amount, on):
        return {"payment_id": pid, "vendor_id": vendor, "bill_id": bill_id, "amount": amount,
                "tds_amount": 0.0, "mode": "BANK", "payment_date": on}

    ins(
        "vendor_payments",
        pay("P-ADV", V_NEW, None, 1000.0, "2026-09-16"),
        pay("P-VB", VB, None, 2240.0, "2026-09-20"),
        pay("P-BX", V_BX, "BX", 1000.0, "2026-09-02"),
    )
    frame_c = {"product_id": "P-FRAME-C", "quantity": 1, "unit_price": 1000.0, "tax_rate": 12.0}
    ins(
        "purchase_orders",
        {"po_id": "PO-IST", "po_number": "PO-IST", "vendor_id": V_IST, "delivery_store_id": DHN,
         "status": "SENT", "total_amount": 1120.0, "sent_at": "2026-08-31T20:00:00",
         "created_at": "2026-08-31T19:55:00", "items": [frame_c]},
    )
    ins(
        "grns",
        {"grn_id": "GRN-IST", "grn_number": "GRN-IST", "vendor_id": V_IST, "store_id": DHN,
         "po_id": "PO-IST", "status": "ACCEPTED", "accepted_at": "2026-08-31T19:00:00",
         "items": [{"product_id": "P-FRAME-C", "received_qty": 1, "accepted_qty": 1, "rejected_qty": 0}]},
    )


# ============================================================================
# The app: the REAL vendors / purchase-invoice / vendor-return / finance routers
# ============================================================================


class _World:
    def __init__(self, client: TestClient, app: FastAPI):
        self._client = client
        self._app = app

    def get(self, path: str, user: dict, **params):
        async def _as_user():
            return dict(user)

        self._app.dependency_overrides[get_current_user] = _as_user
        params = {k: v for k, v in params.items() if v is not None}
        return self._client.get(path, params=params)


@pytest.fixture
def world(mongo_db, monkeypatch):
    return _make_world(mongo_db, monkeypatch)


@pytest.fixture
def probe(probe_db, monkeypatch):
    return _make_world(probe_db, monkeypatch)


def _make_world(mongo_db, monkeypatch):
    from database.repositories.vendor_repository import (
        GRNRepository,
        PurchaseOrderRepository,
        VendorRepository,
    )

    proxy = _DBProxy(mongo_db)
    for mod in (vendors_pkg, finance_pkg, pinv_mod, vret_mod, recon_mod):
        monkeypatch.setattr(mod, "_get_db", lambda: proxy)
    monkeypatch.setattr(vendors_pkg, "get_vendor_repository", lambda: VendorRepository(mongo_db["vendors"]))
    monkeypatch.setattr(
        vendors_pkg,
        "get_purchase_order_repository",
        lambda: PurchaseOrderRepository(mongo_db["purchase_orders"]),
    )
    monkeypatch.setattr(vendors_pkg, "get_grn_repository", lambda: GRNRepository(mongo_db["grns"]))

    app = FastAPI()
    # Same order as main.py: the concrete /purchase-invoices paths before the
    # vendors router, whose catch-all GET /{vendor_id} would swallow them.
    app.include_router(pinv_mod.router, prefix="/vendors/purchase-invoices")
    app.include_router(recon_mod.router, prefix="/vendors")
    app.include_router(vendors_pkg.router, prefix="/vendors")
    app.include_router(vret_mod.router, prefix="/vendor-returns")
    app.include_router(finance_pkg.router, prefix="/finance")
    return _World(TestClient(app), app)


# ============================================================================
# The anchor: the supplier ledger owes exactly what the header says
# ============================================================================


def test_the_supplier_ledger_owes_5540_and_2240(world):
    """Not a finding -- the fixture proven against the ONE payable rule. Both of
    today's ledger readers agree, so every other screen has a number to meet."""
    for vendor, owed, billed in ((VA, 5540.0, 8740.0), (VB, 2240.0, 2240.0)):
        resp = world.get(f"/vendors/{vendor}/ledger", ADMIN)
        assert resp.status_code == 200, resp.text
        ledger = resp.json()["ledger"]
        assert ledger["closing_balance"] == pytest.approx(owed)
        assert ledger["total_billed"] == pytest.approx(billed)

    resp = world.get("/finance/vendor-payments", ADMIN)
    assert resp.status_code == 200, resp.text
    balances = {r["vendor_id"]: r["balance"] for r in resp.json()}
    assert balances[VA] == pytest.approx(5540.0)
    assert balances[VB] == pytest.approx(2240.0)


# ============================================================================
# F56 part 1: every screen that says what we owe reads the ledger
# ============================================================================


def test_f56_ap_aging_keeps_unapplied_money_apart_from_gross_invoices(world):
    resp = world.get("/vendors/ap-aging", ADMIN)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    per_vendor = {v["vendor_id"]: v["net_payable"] for v in body["vendors"]}
    assert set(per_vendor) == {VA, VB}, per_vendor
    _open(
        per_vendor[VA] == pytest.approx(6040.0),
        f"A12: AP aging invoices {per_vendor[VA]}, expected 6040 before the 500 advance",
    )
    _open(
        body["totals"]["net_payable"] == pytest.approx(8280.0),
        f"A12: AP aging total {body['totals']['net_payable']}, gross invoices 8280",
    )
    rows = {v["vendor_id"]: v for v in body["vendors"]}
    assert (rows[VA]["advances"], rows[VA]["balance"]) == (500.0, 5540.0)


def test_f56_cash_flow_payables_are_gross_but_net_position_stays_net(world):
    resp = world.get("/finance/owner-dashboard", ADMIN)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    total = body["payables"]["total"]
    _open(
        total == pytest.approx(8280.0),
        f"A12: Cash Flow payables headline {total}, gross invoices 8280",
    )
    assert body["net_position"] == pytest.approx(
        body["receivables"]["total"] - 7780.0
    ), "net position must retain the supplier net balance"
    assert body["payables"]["advances"] == 500.0


# ============================================================================
# F56 part 2: the 'Purchases this month' report
# ============================================================================


def _report(world, user, **params):
    resp = world.get(REPORT, user, **params)
    assert resp.status_code in (200, 403, 404), resp.text  # a crash is never the finding
    _open(resp.status_code == 200, f"F56: no Purchases-this-month report ({resp.status_code})")
    return resp.json()


def _rows(body):
    return {r["vendor_id"]: r for r in body["vendors"]}


def test_f56_report_september_per_vendor_matches_the_ledger(world):
    body = _report(world, ADMIN, month="2026-09")
    rows = _rows(body)
    expected = {
        VA: dict(ordered=3360.0, received=2240.0, billed=2240.0, paid=1500.0, owed=5540.0, next_due_date="2026-09-09"),
        VB: dict(ordered=2240.0, received=2240.0, billed=2240.0, paid=0.0, owed=2240.0, next_due_date="2026-09-23"),
    }
    assert set(rows) == set(expected), rows
    for vid, exp in expected.items():
        row = rows[vid]
        for key in ("ordered", "received", "billed", "paid", "owed"):
            assert row[key] == pytest.approx(exp[key]), (vid, key, row)
        assert row["next_due_date"] == exp["next_due_date"], (vid, row)
    assert rows[VA]["vendor_name"] == "Jharkhand Optical"
    totals = body["totals"]
    for key, value in dict(ordered=5600.0, received=4480.0, billed=4480.0, paid=1500.0, owed=7780.0).items():
        assert totals[key] == pytest.approx(value), (key, totals)

    # "Every figure must equal the supplier ledger": owed IS the ledger balance.
    for vid in (VA, VB):
        ledger = world.get(f"/vendors/{vid}/ledger", ADMIN).json()["ledger"]
        assert rows[vid]["owed"] == pytest.approx(ledger["closing_balance"])


def test_f56_report_month_picker_reads_august(world):
    """The month picker: August holds B-PAID + B0 and the payment P0, nothing
    ordered or received; owed is the ledger balance at 31 August."""
    body = _report(world, ADMIN, month="2026-08")
    row = _rows(body)[VA]
    for key, value in dict(ordered=0.0, received=0.0, billed=6500.0, paid=1500.0, owed=5000.0).items():
        assert row[key] == pytest.approx(value), (key, row)
    for key, value in dict(ordered=0.0, received=0.0, billed=6500.0, paid=1500.0, owed=5000.0).items():
        assert body["totals"][key] == pytest.approx(value), (key, body["totals"])


@pytest.mark.parametrize("role", ["SALES_STAFF", "SALES_CASHIER", "CASHIER", "STORE_MANAGER"])
def test_f56_report_is_for_the_supplier_balance_readers_only(world, role):
    """Counter roles never see what we owe (F60); managers do not read
    supplier balances today (AP aging / ledger are ADMIN + ACCOUNTANT)."""
    resp = world.get(REPORT, _user(role, PUN, [PUN]), month="2026-09")
    assert resp.status_code in (200, 403, 404), resp.text
    _open(resp.status_code == 403, f"F56: {role} got {resp.status_code} from the report, not 403")


# ============================================================================
# F63: one shop scope, server-side, shared by every Purchase tab
# ============================================================================

_TABS = {
    "orders": ("/vendors/purchase-orders", {}, "purchase_orders", lambda r: r.get("delivery_store_id")),
    "receiving": ("/vendors/grn", {}, "grns", lambda r: r.get("store_id")),
    "invoices": ("/vendors/purchase-invoices", {}, "purchase_invoices", lambda r: r.get("store_id")),
    "returns": ("/vendor-returns", {}, "returns", lambda r: r.get("store_id")),
    "variance": ("/vendors/variance-report", {}, "lines", lambda r: SHOP_OF_PO.get(r.get("po_id"))),
    "recon": ("/vendors/recon/worklists", {}, "stock_yet_to_receive", lambda r: r.get("delivery_store_id")),
    "report": (REPORT, {"month": "2026-09"}, "vendors", lambda r: SHOP_OF_VENDOR.get(r.get("vendor_id"))),
}

# (user, ?store_id, the shops the tab must show -- or 403)
_CASES = {
    "admin opens Purchase (all stores)": (ADMIN, None, {DHN, PUN}),
    "admin picks Dhanbad": (ADMIN, DHN, {DHN}),
    # Only a NON-admin with no shop reads no shop (owner ruling 2026-10-12, R4).
    "admin with no shop (all stores)": (_user("ADMIN", None), None, {DHN, PUN}),
    "Pune accountant (own shop)": (ACCT_PUNE, None, {PUN}),
    "Pune accountant asks for Dhanbad": (ACCT_PUNE, DHN, 403),
}


_MATRIX = [
    pytest.param(_tab, _case, id=f"{_tab}: {_case}") for _tab in _TABS for _case in _CASES
]


@pytest.mark.parametrize("tab,case", _MATRIX)
def test_f63_every_purchase_tab_obeys_one_shop_scope(world, tab, case):
    path, extra, key, shop_of = _TABS[tab]
    user, store, expected = _CASES[case]
    resp = world.get(path, user, store_id=store, **extra)
    assert resp.status_code in (200, 403, 404), resp.text  # a crash is never the finding
    if expected == 403:
        _open(
            resp.status_code == 403,
            f"F63: {tab} answered {resp.status_code} to a Pune login asking for Dhanbad",
        )
        return
    _open(resp.status_code == 200, f"F63: {tab} answered {resp.status_code}")
    shops = {shop_of(r) for r in resp.json()[key]}
    _open(shops == expected, f"F63: {tab} shows shops {sorted(map(str, shops))}, expected {sorted(expected)}")


# ============================================================================
# F63: a first-time admin is not parked on the online store
# ============================================================================


def test_f63_a_first_time_admin_is_not_parked_on_the_online_store(monkeypatch):
    import database.connection as conn
    from api.routers import auth as auth_mod
    from strict_fakes import StrictDB

    db = StrictDB()
    db.seed(
        "stores",
        [
            {"store_id": ONLINE, "store_type": "ONLINE", "is_active": True},
            {"store_id": DHN, "store_type": "RETAIL", "is_active": True},
            {"store_id": PUN, "store_type": "RETAIL", "is_active": True},
        ],
    )
    monkeypatch.setattr(conn, "get_db", lambda: type("H", (), {"db": db})())
    picked = auth_mod._default_active_store({"roles": ["ADMIN"]})
    assert picked in (ONLINE, DHN, PUN), picked
    _open(picked != ONLINE, f"F63: a first-time admin defaults to {picked}, the online store")


# ============================================================================
# F56 round 2 (panel 2026-10-01): one 'we owe' on every screen, every shop
# ============================================================================


def _payables_everywhere(w) -> dict:
    """What we owe, as each screen reads it (all stores), by THE ONE 'WE OWE'
    RULE (round 3 #1): the sum of each supplier's balance above 0. Vendor
    Payments' rows stay signed per supplier, so its 'Total Payable' adds the
    positive ones."""
    dash = w.get("/finance/owner-dashboard", ADMIN).json()["payables"]
    aging = w.get("/vendors/ap-aging", ADMIN).json()["totals"]
    vp = w.get("/finance/vendor-payments", ADMIN).json()
    report = _report(w, ADMIN, month="2026-09")["totals"]
    return {
        "cash_flow": dash["total"],
        "ap_aging": aging["net_payable"],
        "vendor_payments": round(sum(max(r["balance"], 0.0) for r in vp), 2),
        "report": report["owed"],
    }


def _paid_ahead_everywhere(w) -> dict:
    """The money paid ahead to suppliers, a figure apart on each screen."""
    dash = w.get("/finance/owner-dashboard", ADMIN).json()["payables"]
    aging = w.get("/vendors/ap-aging", ADMIN).json()["totals"]
    vp = w.get("/finance/vendor-payments", ADMIN).json()
    return {
        "cash_flow": dash["advances"],
        "ap_aging": aging["advances"],
        "vendor_payments": round(sum(max(-r["balance"], 0.0) for r in vp), 2),
    }


def test_f56_reports_separate_gross_invoices_and_net_suppliers_without_mirrors(probe):
    """A12: invoices 8980, unapplied 3740; positive supplier nets 6240
    and negative supplier net 1000. Transfer mirrors count in none of them."""
    figures = _payables_everywhere(probe)
    assert figures == {"cash_flow": 8980.0, "ap_aging": 8980.0,
                       "vendor_payments": 6240.0, "report": 6240.0}
    ahead = _paid_ahead_everywhere(probe)
    assert ahead == {"cash_flow": 3740.0, "ap_aging": 3740.0, "vendor_payments": 1000.0}


def test_f56_a_transfer_mirror_bill_is_not_a_supplier_purchase(probe):
    """The frames are on the external supplier's bill already; the mirror bill
    (vendor = our own company) must not count them again or show as a supplier."""
    body = _report(probe, ADMIN, month="2026-09")
    rows = _rows(body)
    assert "ENT-A" not in rows, rows["ENT-A"]
    assert body["totals"]["billed"] == pytest.approx(4480.0 + 700.0)  # B1 + B2 + BY
    bok = _report(probe, ADMIN, month="2026-09", store_id=BOK)
    assert bok["vendors"] == [], bok


def test_f56_cash_flow_card_reconciles_to_its_headline(probe):
    """Headline and aging bars describe gross unsettled invoices. Unapplied
    money stays separate even when the same supplier has open invoices."""
    p = probe.get("/finance/owner-dashboard", ADMIN).json()["payables"]
    bars = round(sum(p["buckets"].values()), 2)
    assert bars == pytest.approx(p["total"]) == 8980.0
    assert p["overdue"] <= bars
    assert p["advances"] == p["unallocated_credits"] == pytest.approx(3740.0)


def test_f56_shop_view_is_the_supplier_ledger_and_shops_add_up(world):
    """Jharkhand Optical supplies only Dhanbad, so Dhanbad's view of it IS its
    ledger: owed 5540, paid 1500 in September (P1 1000 + P2 500 on account) --
    not 6040 / 1000 with the on-account money dropped. Dhanbad + Pune = all."""
    dhn = _rows(_report(world, ADMIN, month="2026-09", store_id=DHN))
    _open(
        (dhn[VA]["owed"], dhn[VA]["paid"]) == (5540.0, 1500.0),
        f"F56: Dhanbad says Jharkhand Optical owed {dhn[VA]['owed']} paid {dhn[VA]['paid']}, ledger 5540 / 1500",
    )
    total = _report(world, ADMIN, month="2026-09")["totals"]["owed"]
    parts = sum(_report(world, ADMIN, month="2026-09", store_id=s)["totals"]["owed"] for s in (DHN, PUN))
    _open(parts == pytest.approx(total), f"F56: Dhanbad + Pune owe {parts}, all stores {total}")


def test_f56_an_advance_to_a_never_billed_supplier_is_all_stores_only(probe):
    """V-NEW's 1000 advance (no bills, no shop) shows under All stores only --
    as money paid ahead, never taken off what we owe the others (round 3 #1:
    this pinned All stores owing 1000 less than its shops)."""
    every = _report(probe, ADMIN, month="2026-09")["totals"]
    shops = [_report(probe, ADMIN, month="2026-09", store_id=s)["totals"] for s in (DHN, PUN, BOK)]
    assert sum(t["owed"] for t in shops) == pytest.approx(every["owed"]) == 6240.0
    assert (every["advances"], sum(t["advances"] for t in shops)) == (1000.0, 0.0)
    assert _rows(_report(probe, ADMIN, month="2026-09"))[V_NEW]["owed"] == pytest.approx(-1000.0)


def test_f56_next_due_is_as_at_the_month_end(probe):
    """(a) BX was the bill still owed on 31 August (paid 2 Sep): August's next
    due is its 5 Sep, not yet overdue. (b) BY, dated 1 Sep, did not exist in
    August. (c) Pune Lens Co's supplier net is zero after money paid on
    account, but its invoice still has a due date until explicitly settled.
    September: BY (1 Sep) is the one left, and overdue."""
    aug = _rows(_report(probe, ADMIN, month="2026-08"))
    _open(aug[V_BX]["next_due_date"] == "2026-09-05", f"F56: August next due {aug[V_BX]['next_due_date']}, 2026-09-05")
    assert aug[V_BX]["next_due_overdue"] is False
    assert aug[V_BX]["owed"] == pytest.approx(1000.0)
    sep = _rows(_report(probe, ADMIN, month="2026-09"))
    assert (sep[V_BX]["next_due_date"], sep[V_BX]["next_due_overdue"]) == ("2026-09-01", True)
    _open(
        (sep[VB]["owed"], sep[VB]["next_due_date"]) == (0.0, "2026-09-23"),
        f"F56: Pune Lens Co owed {sep[VB]['owed']}, next due {sep[VB]['next_due_date']} (paid on account)",
    )
    assert (sep[VA]["next_due_date"], sep[VA]["next_due_overdue"]) == ("2026-09-09", True)


def test_f56_report_months_are_ist_months(probe):
    """An order sent and goods accepted between 00:00 and 05:30 IST on the 1st
    (naive-UTC on the last day of the previous month) belong to the new month."""
    sep = _rows(_report(probe, ADMIN, month="2026-09"))
    _open(
        (sep.get(V_IST) or {}).get("ordered") == 1120.0 and sep[V_IST]["received"] == pytest.approx(1120.0),
        f"F56: the 1 Sep 01:30 IST order is not September's: {sep.get(V_IST)}",
    )
    assert V_IST not in _rows(_report(probe, ADMIN, month="2026-08"))


def test_f63_supplier_balances_obey_the_shop_asked_for(world):
    """The Suppliers tab sends the Purchase shop: one shop's balances are its
    share of each supplier ledger, and a Pune login cannot ask for Dhanbad."""
    def balances(user, store):
        resp = world.get("/finance/vendor-payments", user, store_id=store)
        return resp.status_code, {r["vendor_id"]: r["balance"] for r in resp.json()} if resp.status_code == 200 else None

    assert balances(ADMIN, DHN) == (200, {VA: 5540.0, VB: 0.0})
    assert balances(ACCT_PUNE, PUN) == (200, {VA: 0.0, VB: 2240.0})
    assert balances(ACCT_PUNE, DHN)[0] == 403


# ============================================================================
# Owner ruling 2026-10-12 (R4): a login with no shop reads no shop
# ============================================================================
# A store manager or accountant whose login has no shop used to read EVERY
# shop on every Purchase tab: resolve_store_scope gave them no filter, the
# same answer it gives an admin. The one rule now scopes them to NO shop --
# every tab and finance read it scopes answers empty -- and naming a shop is a
# 403 with the plain message (api.dependencies.NO_SHOP_DETAIL).

_NO_SHOP_READS = {
    **{tab: (path, extra) for tab, (path, extra, _key, _shop) in _TABS.items()},
    "suppliers money": ("/finance/vendor-payments", {}),
    "AP aging": ("/vendors/ap-aging", {}),
    "supplier ledger": (f"/vendors/{VA}/ledger", {}),
    "supplier bills": (f"/vendors/{VA}/bills", {}),
    "owner dashboard": ("/finance/owner-dashboard", {}),
    "cash-flow forecast": ("/finance/cash-flow-forecast", {}),
    "ITC register": ("/finance/itc-register", {}),
    "survival cash-flow": ("/finance/survival-cashflow", {}),
}
# The reads a store manager may open at all; the rest (supplier money, the
# report, bills, recon) refuse the role before any shop is resolved.
_MANAGER_READS = {"orders", "receiving", "returns", "variance"}


@pytest.mark.parametrize("role", ["STORE_MANAGER", "ACCOUNTANT"])
@pytest.mark.parametrize("read", list(_NO_SHOP_READS))
def test_r4_a_login_with_no_shop_reads_no_shop(world, read, role):
    path, extra = _NO_SHOP_READS[read]
    resp = world.get(path, _user(role, None), **extra)
    opens = role == "ACCOUNTANT" or read in _MANAGER_READS
    if opens:
        _open(
            resp.status_code == 200,
            f"R4: a {role} with no shop could not open {read}: {resp.status_code} {resp.text[:200]}",
        )
    else:
        assert resp.status_code == 403, (read, role, resp.text[:200])
    for shop in (DHN, PUN):
        assert shop not in resp.text, (read, role, resp.text[:300])


@pytest.mark.parametrize("role", ["STORE_MANAGER", "ACCOUNTANT"])
@pytest.mark.parametrize("read", [t for t in _TABS if t != "recon"])
def test_r4_a_login_with_no_shop_naming_one_is_told_why(world, read, role):
    from api.dependencies import NO_SHOP_DETAIL

    path, extra = _NO_SHOP_READS[read]
    if role != "ACCOUNTANT" and read not in _MANAGER_READS:
        pytest.skip("the role gate refuses this read before any shop is asked")
    resp = world.get(path, _user(role, None), store_id=DHN, **extra)
    assert resp.status_code == 403, (read, role, resp.text[:200])
    assert resp.json()["detail"] == NO_SHOP_DETAIL, (read, role, resp.json())


# ============================================================================
# Round 3 (review 2026-10-01): a rebate credit note and a post-dated cheque
# ============================================================================

V_REB = "V-REB"  # bill R1 + the rebate engine's own credit-note shape
V_PDC = "V-PDC"  # bill PD1 paid by a cheque dated 15 November


def _seed_round3(db) -> None:
    """The base world plus two suppliers.

      * V-REB (Dhanbad): bill R1 1 Sep 1000; the credit note rebate_engine.post
        writes -- no 'date', no bill_id, an offset-aware UTC created_at.
        Ledger: 1000 - 100 = 900.
      * V-PDC (Pune): bill PD1 20 Sep 5000; a payment of 5000 against it dated
        15 Nov (keyed on 1 Oct). Until 15 Nov we still owe 5000.
    """
    _seed(db)
    db["vendors"].insert_many([
        {"vendor_id": V_REB, "legal_name": "Rebate Frames", "trade_name": "Rebate Frames"},
        {"vendor_id": V_PDC, "legal_name": "Cheque Lens Co", "trade_name": "Cheque Lens Co"},
    ])
    db["vendor_bills"].insert_many([
        {"bill_id": "R1", "vendor_id": V_REB, "store_id": DHN, "bill_number": "R1",
         "bill_date": "2026-09-01", "due_date": "2026-10-01", "total_amount": 1000.0,
         "total": 1000.0, "status": "OUTSTANDING"},
        {"bill_id": "PD1", "vendor_id": V_PDC, "store_id": PUN, "bill_number": "PD1",
         "bill_date": "2026-09-20", "due_date": "2026-10-20", "total_amount": 5000.0,
         "total": 5000.0, "status": "OUTSTANDING"},
    ])
    # rebate_engine.post's credit-note mirror, field for field.
    db["vendor_debit_notes"].insert_one({
        "_id": "VCN-REB-1", "credit_note_number": "VCN-REB-1", "vendor_id": V_REB,
        "amount": 100.0, "amount_paise": 10000, "bill_id": None, "source": "VOLUME_REBATE",
        "rebate_id": "RB-1", "created_by": "u-admin", "created_at": "2026-09-20T10:00:00.123456+00:00",
    })
    db["vendor_payments"].insert_one({
        "payment_id": "P-PDC", "vendor_id": V_PDC, "bill_id": "PD1", "amount": 5000.0,
        "tds_amount": 0.0, "mode": "CHEQUE", "payment_date": "2026-11-15",
        "created_at": "2026-10-01T05:00:00",
    })


@pytest.fixture(scope="module")
def round3_db():
    yield from _fresh_db(_seed_round3)


def _today(monkeypatch, day: str):
    """Pin the IST 'today' every payable figure is struck on."""
    from datetime import datetime as _dt

    from api.services import ap_engine as _ape

    monkeypatch.setattr(_ape, "now_ist_naive", lambda: _dt.fromisoformat(day + "T12:00:00"))


@pytest.fixture
def round3(round3_db, monkeypatch):
    _today(monkeypatch, "2026-10-01")
    return _make_world(round3_db, monkeypatch)


def test_r3_a_rebate_credit_note_does_not_crash_the_report(round3):
    """The rebate engine's aware created_at sorted beside naive bill dates
    raised TypeError: the whole report (and the ledger) answered 500."""
    resp = round3.get(REPORT, ADMIN, month="2026-09")
    assert resp.status_code == 200, resp.text
    row = _rows(resp.json())[V_REB]
    assert (row["billed"], row["owed"]) == (1000.0, 900.0), row
    led = round3.get(f"/vendors/{V_REB}/ledger", ADMIN)
    assert led.status_code == 200, led.text
    assert led.json()["ledger"]["closing_balance"] == pytest.approx(900.0)
    vp = round3.get("/finance/vendor-payments", ADMIN)
    assert vp.status_code == 200, vp.text
    assert {r["vendor_id"]: r["balance"] for r in vp.json()}[V_REB] == pytest.approx(900.0)


def test_r3_a_post_dated_cheque_is_unpaid_on_every_screen_until_its_day(round3, monkeypatch):
    """One as-of day (month end, clamped to today): on 1 Oct the 15 Nov cheque
    has not been paid -- the October report, Cash Flow, AP aging, the Suppliers
    card and the ledger all owe Cheque Lens Co 5000."""
    def everywhere(w, month):
        aging = {v["vendor_id"]: v["net_payable"] for v in w.get("/vendors/ap-aging", ADMIN).json()["vendors"]}
        vp = {r["vendor_id"]: r["balance"] for r in w.get("/finance/vendor-payments", ADMIN).json()}
        return {
            "report": _rows(_report(w, ADMIN, month=month))[V_PDC]["owed"],
            "ap_aging": aging.get(V_PDC, 0.0),
            "vendor_payments": vp[V_PDC],
            "ledger": w.get(f"/vendors/{V_PDC}/ledger", ADMIN).json()["ledger"]["closing_balance"],
        }

    figures = everywhere(round3, "2026-10")
    _open(set(figures.values()) == {5000.0}, f"F56: a post-dated cheque splits 'we owe': {figures}")
    totals = _payables_everywhere_r3(round3, "2026-10")
    assert totals == {"cash_flow": 14280.0, "ap_aging": 14280.0,
                      "vendor_payments": 13680.0, "report": 13680.0}

    # On 20 Nov the cheque has been paid: every screen says 0, and September's
    # report (as at 30 Sep) still says 5000 was owed then.
    _today(monkeypatch, "2026-11-20")
    figures = everywhere(round3, "2026-11")
    _open(set(figures.values()) == {0.0}, f"F56: after the cheque's day: {figures}")
    assert _rows(_report(round3, ADMIN, month="2026-09"))[V_PDC]["owed"] == pytest.approx(5000.0)


def _payables_everywhere_r3(w, month) -> dict:
    dash = w.get("/finance/owner-dashboard", ADMIN).json()["payables"]
    aging = w.get("/vendors/ap-aging", ADMIN).json()["totals"]
    vp = w.get("/finance/vendor-payments", ADMIN).json()
    return {
        "cash_flow": dash["total"],
        "ap_aging": aging["net_payable"],
        "vendor_payments": round(sum(r["balance"] for r in vp), 2),
        "report": _report(w, ADMIN, month=month)["totals"]["owed"],
    }


def test_r3_parse_date_is_always_naive_ist():
    from datetime import datetime as _dt

    from api.services import ap_engine as _ape

    assert _ape.parse_date("2026-09-20T20:00:00+00:00") == _dt(2026, 9, 21, 1, 30)
    assert _ape.parse_date("2026-09-20") == _dt(2026, 9, 20)
    rows = _ape.build_ledger(
        [{"bill_id": "B", "bill_date": "2026-09-01", "total_amount": 10}],
        [],
        [{"amount": 1, "created_at": "2026-09-02T00:00:00Z"}],
    )
    assert [r["type"] for r in rows["entries"]] == ["BILL", "DEBIT_NOTE"]


# ============================================================================
# Round 3, problem 4: the Suppliers balances keep a login's own shop even when
# the request is edited (F63) -- the shop rule is the server's, not the browser's
# ============================================================================


@pytest.mark.parametrize("role", ["ACCOUNTANT", "STORE_MANAGER", "AREA_MANAGER"])
def test_f63_supplier_balances_keep_a_pune_login_on_pune_with_store_id_dropped(world, role):
    """The Suppliers tab sends the Purchase shop, but a Pune login that drops
    ?store_id got every shop: Jharkhand Optical owing 5540, billed 8740 and
    ordered 17839 -- all of it Dhanbad's. With no store_id it is Pune's share
    only (resolve_store_scope: the caller's active shop). After #1161 the
    managers are refused outright, which keeps Dhanbad hidden as well."""
    resp = world.get("/finance/vendor-payments", _user(role, PUN, [PUN]))
    assert resp.status_code in (200, 403), resp.text
    if resp.status_code == 403:  # the payables gate (#1161) refuses a manager
        assert role != "ACCOUNTANT", resp.text
        return
    rows = {r["vendor_id"]: r for r in resp.json()}
    seen = {vid: (r["balance"], r["total_billed"], r["po_total"]) for vid, r in rows.items()}
    _open(
        seen == {VA: (0.0, 0.0, 0.0), VB: (2240.0, 2240.0, 6720.0)},
        f"F63: a Pune {role} with store_id dropped sees {seen}, not Pune's share only",
    )


def test_f63_supplier_balances_admin_with_no_store_id_sees_every_shop(world):
    """The same request from an admin is every shop: both ledgers whole, and
    every order to each supplier (draft and cancelled included) in po_total."""
    resp = world.get("/finance/vendor-payments", ADMIN)
    assert resp.status_code == 200, resp.text
    seen = {r["vendor_id"]: (r["balance"], r["total_billed"], r["po_total"]) for r in resp.json()}
    assert seen == {VA: (5540.0, 8740.0, 17839.0), VB: (2240.0, 2240.0, 6720.0)}, seen


# ============================================================================
# Round 4 (review r1 #4, #8/#32, #9/#36): the report says its as-of day, values
# a receipt with no order at its own price, and names the money in no shop
# ============================================================================

V_DC = "V-DC"  # a delivery challan, no order: 4 x 500 @ 5% accepted, billed 2100
V_DC0 = "V-DC0"  # a challan line with no price anywhere
V_LEG = "V-LEG"  # a legacy order line with no tax_rate
V_NOSHOP = "V-NOSHOP"  # a bill booked with no shop, part paid against it


def _seed_round4(db) -> None:
    """The probe world (V-NEW's 1000 advance, recorded with no shop, is in no
    shop) plus:

      * V-DC (Dhanbad): challan DC1 (po_id None), 4 accepted at 500 + 5% GST
        on 10 Sep = 2100; billed BC1 2100 on 15 Sep.
      * V-DC0 (Dhanbad): challan DC0, 3 accepted, no price on the receipt.
      * V-LEG (Pune): order PO-LEG sent 3 Sep, 2 x 1000 and NO tax_rate on the
        line (the flat-18% era: total 2360); 2 accepted on 8 Sep.
      * V-NOSHOP: bill NS1 700 on 5 Sep booked with no shop; 200 paid against
        it on 6 Sep. Owed 500, in no shop.

    All stores owe 5240 + 2100 + 500 = 7840. Dhanbad 5540 + 700 + 2100 = 8340,
    Pune 0, Bokaro 0; in no shop 500 - 1000 = -500.
    """
    _seed_probe(db)
    db["vendors"].insert_many([
        {"vendor_id": V_DC, "legal_name": "Challan Lens Co", "trade_name": "Challan Lens Co"},
        {"vendor_id": V_DC0, "legal_name": "No Price Lens Co", "trade_name": "No Price Lens Co"},
        {"vendor_id": V_LEG, "legal_name": "Legacy Frames", "trade_name": "Legacy Frames"},
        {"vendor_id": V_NOSHOP, "legal_name": "Services Co", "trade_name": "Services Co"},
    ])

    def challan(grn_id, vendor, items):
        return {"grn_id": grn_id, "grn_number": grn_id, "vendor_id": vendor, "store_id": DHN,
                "po_id": None, "grn_subtype": "DELIVERY_CHALLAN", "dc_number": grn_id,
                "status": "ACCEPTED", "accepted_at": "2026-09-10T11:00:00", "items": items}

    db["grns"].insert_many([
        challan("DC1", V_DC, [{"product_id": "P-LENS-1", "received_qty": 4, "accepted_qty": 4,
                               "rejected_qty": 0, "unit_price": 500.0, "tax_rate": 5.0}]),
        challan("DC0", V_DC0, [{"product_id": "P-LENS-2", "received_qty": 3, "accepted_qty": 3,
                                "rejected_qty": 0}]),
        {"grn_id": "GRN-LEG", "grn_number": "GRN-LEG", "vendor_id": V_LEG, "store_id": PUN,
         "po_id": "PO-LEG", "status": "ACCEPTED", "accepted_at": "2026-09-08T11:00:00",
         "items": [{"product_id": "P-FRAME-L", "received_qty": 2, "accepted_qty": 2, "rejected_qty": 0}]},
    ])
    db["purchase_orders"].insert_one(
        {"po_id": "PO-LEG", "po_number": "PO-LEG", "vendor_id": V_LEG, "delivery_store_id": PUN,
         "status": "RECEIVED", "total_amount": 2360.0, "sent_at": "2026-09-03T10:00:00",
         "created_at": "2026-09-03T08:00:00",
         "items": [{"product_id": "P-FRAME-L", "quantity": 2, "unit_price": 1000.0}]},
    )
    db["vendor_bills"].insert_many([
        {"bill_id": "BC1", "vendor_id": V_DC, "store_id": DHN, "bill_number": "BC1",
         "bill_date": "2026-09-15", "due_date": "2026-10-15", "total_amount": 2100.0,
         "total": 2100.0, "status": "OUTSTANDING", "linked_dc_ids": ["DC1"]},
        {"bill_id": "NS1", "vendor_id": V_NOSHOP, "store_id": None, "bill_number": "NS1",
         "bill_date": "2026-09-05", "due_date": "2026-10-05", "total_amount": 700.0,
         "total": 700.0, "status": "PARTIAL"},
    ])
    db["vendor_payments"].insert_one(
        {"payment_id": "P-NS1", "vendor_id": V_NOSHOP, "bill_id": "NS1", "amount": 200.0,
         "tds_amount": 0.0, "mode": "BANK", "payment_date": "2026-09-06"},
    )


@pytest.fixture(scope="module")
def round4_db():
    yield from _fresh_db(_seed_round4)


@pytest.fixture
def round4(round4_db, monkeypatch):
    _today(monkeypatch, "2026-10-01")
    return _make_world(round4_db, monkeypatch)


def _stored(coll: str, field: str, key: str) -> dict:
    """One stored doc, read through the proxy the routers were handed."""
    return vendors_pkg._get_db().get_collection(coll).find_one({field: key}, {"_id": 0})


def test_r4_the_report_says_the_day_owed_is_struck_on(round4):
    """#8/#32: owed and next due are struck on the month's end, or today for
    the month we are in -- the body says which day, so the screen can print
    'Owed as at <day>' instead of 'the end of the month'."""
    assert _report(round4, ADMIN, month="2026-09")["as_of"] == "2026-09-30"
    assert _report(round4, ADMIN, month="2026-10")["as_of"] == "2026-10-01"
    # A month not yet begun is today's balance, and says so.
    assert _report(round4, ADMIN, month="2027-03")["as_of"] == "2026-10-01"
    assert _report(round4, ACCT_PUNE, month="2026-08")["as_of"] == "2026-08-31"


def test_r4_received_values_a_challan_with_no_order_at_its_own_price(round4):
    """#9/#36: goods accepted on a delivery challan with no order read
    Received Rs 0 beside Billed Rs 2,100 -- 'billed for goods never received'.
    The receipt line's own price and rate value them; a line with no price at
    all counts 0 and the body says how many such lines there are."""
    body = _report(round4, ADMIN, month="2026-09")
    rows = _rows(body)
    _open(
        rows[V_DC]["received"] == pytest.approx(2100.0),
        f"F56: a no-order challan reads Received {rows[V_DC]['received']}, its goods are worth 2100",
    )
    assert rows[V_DC]["billed"] == pytest.approx(2100.0)
    assert V_DC0 not in rows, rows.get(V_DC0)  # nothing priced, nothing billed: no row
    assert body["unpriced_receipt_lines"] == 1
    # One shop's view counts its own receipts only.
    assert _report(round4, ADMIN, month="2026-09", store_id=PUN)["unpriced_receipt_lines"] == 0
    assert _report(round4, ADMIN, month="2026-09", store_id=DHN)["unpriced_receipt_lines"] == 1


def test_r4_a_legacy_order_line_with_no_gst_rate_counts_as_its_bill_draft_does(round4):
    """A legacy order line with no tax_rate: Received counts it WITHOUT GST,
    exactly as the bill draft (lines_from_grn reads the missing rate as 0%),
    never at a rate the order never stated."""
    from api.services import purchase_invoice_engine as pinv_engine

    po = _stored("purchase_orders", "po_id", "PO-LEG")
    grn = _stored("grns", "grn_id", "GRN-LEG")
    draft = pinv_engine.lines_from_grn(grn, po)
    drafted = sum(ln["qty"] * ln["unit_price"] * (1 + ln["gst_rate"] / 100) for ln in draft)
    row = _rows(_report(round4, ADMIN, month="2026-09"))[V_LEG]
    assert (row["ordered"], row["received"]) == (2360.0, 2000.0), row
    assert row["received"] == pytest.approx(drafted)


def test_r4_the_money_in_no_shop_is_named_and_the_shops_add_up(round4):
    """#4: a bill booked with no shop (and the money naming it) and money
    recorded with no shop for a never-billed supplier count under All stores
    only. All stores says how much that is, so the shops plus it add up --
    owed and paid ahead each on its own (round 3 #1: this pinned the no-shop
    figure as 500 owed less V-NEW's 1000 advance = -500, and All stores
    owing 7840 = 8840 owed less that advance)."""
    every = _report(round4, ADMIN, month="2026-09")
    _open(
        (every.get("unassigned_owed"), every.get("unassigned_advances")) == (500.0, 1000.0),
        "F56: All stores does not say what is owed and paid ahead in no shop: "
        f"{every.get('unassigned_owed')} / {every.get('unassigned_advances')}",
    )
    assert (every["totals"]["owed"], every["totals"]["advances"]) == (8840.0, 1000.0)
    shops = {s: _report(round4, ADMIN, month="2026-09", store_id=s) for s in (DHN, PUN, BOK)}
    assert {s: b["totals"]["owed"] for s, b in shops.items()} == {DHN: 8340.0, PUN: 0.0, BOK: 0.0}
    for k, unplaced in (("owed", "unassigned_owed"), ("advances", "unassigned_advances")):
        assert sum(b["totals"][k] for b in shops.values()) + every[unplaced] == pytest.approx(every["totals"][k])
    # A one-shop view has no 'no shop' figure; nor does a Pune login's own view.
    assert all(b["unassigned_owed"] is None and b["unassigned_advances"] is None for b in shops.values())
    assert _report(round4, ACCT_PUNE, month="2026-09")["unassigned_owed"] is None


def test_r4_the_shops_add_up_in_the_base_world_with_nothing_unplaced(world):
    """Every bill and every rupee in the base world has a shop: 0 in no shop."""
    assert _report(world, ADMIN, month="2026-09")["unassigned_owed"] == pytest.approx(0.0)


# ============================================================================
# Round 5 (review r2 #3): Received is what went INTO STOCK, in the month it
# went in -- never a line held back for cataloguing, and a re-accept never
# moves a closed month's receipts
# ============================================================================

from datetime import datetime, timezone  # noqa: E402

from tests.ist_business_day import business_day  # noqa: E402

V_HOLD = "V-HOLD"  # PO-H: 1 x P-CAT (catalogued) + 2 x P-NEW (not yet), 1000 + 12%


class _Clock(datetime):
    """datetime.now() on the receiving box (naive UTC), set by the test."""

    at = datetime(2026, 9, 25, 6, 0, 0)

    @classmethod
    def now(cls, tz=None):
        return cls.at if tz is None else cls.at.replace(tzinfo=timezone.utc).astimezone(tz)


def _freeze_receiving_clock(monkeypatch):
    """Keep receipt event strings and stock BSON dates on the same test clock."""
    from database.repositories import base_repository

    from api.routers.vendors import grn_accept, grn_accept_lock
    from api.utils import event_time

    for mod in (grn_accept, grn_accept_lock, base_repository):
        monkeypatch.setattr(mod, "datetime", _Clock)
    # The event helper and both receipt modules hold separate clock bindings.
    # Read _Clock.at on every call so a later acceptance advances all of them.
    for mod in (event_time, grn_accept, grn_accept_lock):
        monkeypatch.setattr(mod, "utc_now", lambda: _Clock.now(timezone.utc))


def _catalogued(pid: str) -> dict:
    """A catalogue-complete frame with its cost already known (nothing to promote)."""
    return {
        "product_id": pid, "category": "FRAME", "catalog_status": "ACTIVE",
        "attributes": {"brand_name": "RB", "model_no": "M-" + pid, "colour_code": "BLK"},
        "mrp": 5000.0, "offer_price": 4500.0, "hsn_code": "9003", "gst_rate": 5.0,
        "cost_price": 1000.0, "cost_source": "TEST",
    }


class _Spine:
    """The products spine receiving checks: P-NEW joins it on 'Catalog now'."""

    def __init__(self, *pids):
        self.products = {p: _catalogued(p) for p in pids}

    def find_by_id(self, pid):
        doc = self.products.get(pid)
        return dict(doc) if doc else None

    def update(self, pid, fields):
        self.products.get(pid, {}).update(fields)
        return pid in self.products


def _seed_held(db) -> None:
    db["vendors"].insert_one({"vendor_id": V_HOLD, "legal_name": "Held Frames", "trade_name": "Held Frames"})
    db["purchase_orders"].insert_one({
        "po_id": "PO-H", "po_number": "PO-H", "vendor_id": V_HOLD, "delivery_store_id": DHN,
        "status": "SENT", "total_amount": 3360.0, "sent_at": "2026-09-02T10:00:00",
        "created_at": "2026-09-02T08:00:00",
        "items": [
            {"product_id": "P-CAT", "quantity": 1, "unit_price": 1000.0, "tax_rate": 12.0},
            {"product_id": "P-NEW", "quantity": 2, "unit_price": 1000.0, "tax_rate": 12.0},
        ],
    })
    db["grns"].insert_one({
        "_id": "GRN-H", "grn_id": "GRN-H", "grn_number": "GRN-H", "vendor_id": V_HOLD,
        "store_id": DHN, "po_id": "PO-H", "status": "PENDING", "created_at": "2026-09-25T05:00:00",
        "items": [
            {"product_id": "P-CAT", "received_qty": 1, "accepted_qty": 1, "rejected_qty": 0},
            {"product_id": "P-NEW", "received_qty": 2, "accepted_qty": 2, "rejected_qty": 0},
        ],
    })


@pytest.fixture
def held(monkeypatch):
    """The real accept engine (grn_accept) over its own Mongo, clock in hand."""
    from database.repositories.product_repository import StockRepository

    gen = _fresh_db(_seed_held)
    db = next(gen)
    world = _make_world(db, monkeypatch)
    spine = _Spine("P-CAT")
    monkeypatch.setenv("PM_MIRROR_ENABLED", "")
    monkeypatch.setattr(vendors_pkg, "get_stock_repository", lambda: StockRepository(db["stock_units"]))
    monkeypatch.setattr(vendors_pkg, "get_product_repository", lambda: spine)
    _freeze_receiving_clock(monkeypatch)
    _today(monkeypatch, "2026-10-02")
    yield world, db, spine
    next(gen, None)


def _accept(day_utc: datetime) -> dict:
    import asyncio

    _Clock.at = day_utc
    return asyncio.new_event_loop().run_until_complete(vendors_pkg.accept_grn("GRN-H", ADMIN))


def _received(world, month: str, **params) -> float:
    return _rows(_report(world, ADMIN, month=month, **params)).get(V_HOLD, {}).get("received", 0.0)


def test_r5_received_is_what_went_into_stock_in_the_month_it_went_in(held):
    """#3: GRN-H is accepted on 25 Sep with P-NEW not yet catalogued, so only
    P-CAT goes into stock (PARTIALLY_ACCEPTED, P-NEW held). September read
    Received Rs 3,360 -- Rs 2,240 of it for 2 frames not in stock. On 2 Oct,
    after 'Catalog now', the receipt is accepted again; that rewrote
    accepted_at, so September fell to Rs 0 and October read Rs 3,360: a closed
    month changed and the frame really received in September left it."""
    world, db, spine = held
    first = _accept(datetime(2026, 9, 25, 6, 0, 0))  # 11:30 IST, 25 Sep
    assert (first["grn_status"], first["units_added"]) == ("PARTIALLY_ACCEPTED", 1), first
    assert [h["product_id"] for h in first["unresolved_lines"]] == ["P-NEW"]
    _open(
        _received(world, "2026-09") == pytest.approx(1120.0),
        f"F56: September Received {_received(world, '2026-09')} counts the 2 held frames (in stock: 1120)",
    )
    assert _received(world, "2026-09", store_id=DHN) == pytest.approx(1120.0)
    assert _rows(_report(world, ADMIN, month="2026-09"))[V_HOLD]["ordered"] == pytest.approx(3360.0)

    spine.products["P-NEW"] = _catalogued("P-NEW")  # 'Catalog now'
    again = _accept(datetime(2026, 10, 2, 6, 0, 0))
    assert (again["grn_status"], again["units_added"]) == ("ACCEPTED", 2), again
    stored = db["grns"].find_one({"grn_id": "GRN-H"})
    # Receiving preserves the first accept; the stock's mint dates place
    # the later catalogue release in October without changing September.
    assert str(stored["accepted_at"]).startswith("2026-09-25") and stored["unresolved_lines"] == []
    assert stored["accepted_at"] == "2026-09-25T06:00:00+00:00"
    assert stored["last_accepted_at"] == "2026-10-02T06:00:00+00:00"
    _open(
        (_received(world, "2026-09"), _received(world, "2026-10")) == (1120.0, 2240.0),
        "F56: after the re-accept September Received is "
        f"{_received(world, '2026-09')} and October {_received(world, '2026-10')} (want 1120 and 2240)",
    )
    # Pune never received any of it.
    assert _received(world, "2026-09", store_id=PUN) == 0.0


@pytest.fixture
def stocked(monkeypatch):
    """Receipts written by hand, each with the stock_units its accepts minted."""

    def seed(db):
        db["vendors"].insert_one({"vendor_id": V_HOLD, "legal_name": "Held Frames", "trade_name": "Held Frames"})
        db["purchase_orders"].insert_one({
            "po_id": "PO-S", "po_number": "PO-S", "vendor_id": V_HOLD, "delivery_store_id": DHN,
            "status": "PARTIALLY_RECEIVED", "total_amount": 0.0, "sent_at": "2026-07-01T10:00:00",
            "items": [
                {"product_id": "P-A", "quantity": 9, "unit_price": 100.0, "tax_rate": 0.0},
                {"product_id": "P-B", "quantity": 9, "unit_price": 1000.0, "tax_rate": 0.0},
            ],
        })

        def grn(grn_id, status, accepted_at, items, unresolved=()):
            return {"grn_id": grn_id, "grn_number": grn_id, "vendor_id": V_HOLD, "store_id": DHN,
                    "po_id": "PO-S", "status": status, "accepted_at": accepted_at,
                    "unresolved_lines": [{"product_id": p, "accepted_qty": q, "reason": "not_catalogued"}
                                         for p, q in unresolved],
                    "items": [{"product_id": p, "accepted_qty": q} for p, q in items]}

        def unit(grn_id, pid, at, line=None, **extra):
            doc = {"source_type": "GRN", "source_id": grn_id, "product_id": pid, "created_at": at,
                   "store_id": DHN, "status": "AVAILABLE", **extra}
            if line is not None:
                doc["grn_line_index"] = line
            return doc

        db["grns"].insert_many([
            # Held on 10 Sep, nothing in stock_units at all (a receipt from
            # before units named it): its own word, held line left out.
            grn("G-OLD", "PARTIALLY_ACCEPTED", "2026-09-10T06:00:00", [("P-A", 1), ("P-B", 2)],
                unresolved=[("P-B", 2)]),
            # Accepted 12 Sep before units carried their line: two lines of
            # P-A, product-keyed mint put 2 units in; a serial captured
            # against it later is a row of its own.
            grn("G-LEG", "ACCEPTED", "2026-09-12T06:00:00", [("P-A", 1), ("P-A", 2)]),
            # Partly accepted 25 Sep; a re-accept on 3 Oct minted P-B's 2 units
            # then stopped before restamping accepted_at.
            grn("G-HALF", "PARTIALLY_ACCEPTED", "2026-09-25T06:00:00", [("P-A", 1), ("P-B", 2)],
                unresolved=[("P-B", 2)]),
        ])
        db["stock_units"].insert_many([
            unit("G-LEG", "P-A", datetime(2026, 9, 12, 6, 0)),
            unit("G-LEG", "P-A", datetime(2026, 9, 12, 6, 0)),
            unit("G-LEG", "P-A", "2026-09-20T06:00:00", serial_tracked=True, serial="SN-1"),
            unit("G-HALF", "P-A", datetime(2026, 9, 25, 6, 0), line=0, line_unit_seq=0),
            unit("G-HALF", "P-B", datetime(2026, 10, 3, 6, 0), line=1, line_unit_seq=0),
            unit("G-HALF", "P-B", datetime(2026, 10, 3, 6, 0), line=1, line_unit_seq=1),
        ])

    gen = _fresh_db(seed)
    db = next(gen)
    _today(monkeypatch, "2026-10-05")
    yield _make_world(db, monkeypatch)
    next(gen, None)


def test_r5_received_counts_units_in_stock_never_held_lines_or_serial_rows(stocked):
    """September: G-OLD's P-A 100 (its held P-B 2000 is not stock), G-LEG's two
    minted units 200 (the serial row is not a third), G-HALF's P-A 100 -> 400.
    October: G-HALF's P-B 2000, put in on 3 Oct though its accepted_at still
    says 25 Sep."""
    _open(
        (_received(stocked, "2026-09"), _received(stocked, "2026-10")) == (400.0, 2000.0),
        f"F56: Received Sep {_received(stocked, '2026-09')} / Oct {_received(stocked, '2026-10')}, "
        "want 400 / 2000 (only units put into stock, each in its month)",
    )


@pytest.fixture
def off_status(monkeypatch):
    """Receipts whose status no longer says 'accepted' while their units are
    on the shelf: G-ESC escalated after its 15 Sep accept (an escalate had no
    status precondition), G-STOP left PENDING by an accept that minted one
    unit on 20 Sep and stopped. G-VOID put nothing in stock."""

    def seed(db):
        db["vendors"].insert_one({"vendor_id": V_HOLD, "legal_name": "Held Frames", "trade_name": "Held Frames"})
        db["purchase_orders"].insert_one({
            "po_id": "PO-S", "po_number": "PO-S", "vendor_id": V_HOLD, "delivery_store_id": DHN,
            "status": "PARTIALLY_RECEIVED", "total_amount": 0.0, "sent_at": "2026-07-01T10:00:00",
            "items": [{"product_id": "P-A", "quantity": 9, "unit_price": 100.0, "tax_rate": 0.0}],
        })
        db["grns"].insert_many([
            {"grn_id": g, "grn_number": g, "vendor_id": V_HOLD, "store_id": DHN, "po_id": "PO-S",
             "status": status, **({"accepted_at": at} if at else {}),
             "items": [{"product_id": "P-A", "accepted_qty": q}]}
            for g, status, at, q in (
                ("G-ESC", "ESCALATED", "2026-09-15T06:00:00", 3),
                ("G-STOP", "PENDING", None, 2),
                ("G-VOID", "VOID", None, 5),
            )
        ])
        db["stock_units"].insert_many([
            {"source_type": "GRN", "source_id": g, "product_id": "P-A", "created_at": at,
             "grn_line_index": 0, "line_unit_seq": i, "store_id": DHN, "status": "AVAILABLE"}
            for g, at, n in (("G-ESC", datetime(2026, 9, 15, 6, 0), 3), ("G-STOP", datetime(2026, 9, 20, 6, 0), 1))
            for i in range(n)
        ])

    gen = _fresh_db(seed)
    db = next(gen)
    _today(monkeypatch, "2026-10-05")
    yield _make_world(db, monkeypatch)
    next(gen, None)


def test_received_is_the_stock_whatever_the_receipts_status_says(off_status):
    """Panel 2026-10-13: Received counted a receipt's goods only while its
    status read ACCEPTED / PARTIALLY_ACCEPTED, so escalating an accepted
    receipt took its goods out of Received while they sat on the shelf.
    September: G-ESC's 3 units 300 + G-STOP's 1 unit 100 = 400."""
    _open(
        _received(off_status, "2026-09") == 400.0,
        f"F56: September Received {_received(off_status, '2026-09')}, want 400 (the units in stock)",
    )
    assert _received(off_status, "2026-10") == 0.0


# ============================================================================
# Round 6 (review round 3 #1, report side): THE ONE 'WE OWE' RULE -- owed adds
# only the suppliers we owe; money paid ahead to another supplier is its own
# figure and is never taken off it
# ============================================================================

V_ADV = "V-ADV"  # paid 11,000 against a 1,000 bill: 10,000 paid ahead
V_OWE = "V-OWE"  # a 5,000 bill, due 9 Sep, nothing paid


def _seed_one_rule(db) -> None:
    """Two Dhanbad suppliers, nothing else.

      * V-ADV: bill BA 1 Aug 1000; 11,000 paid on account on 2 Aug, stamped
        Dhanbad. Ledger -10,000: paid ahead.
      * V-OWE: bill BB 10 Aug 5000, due 9 Sep, unpaid. Ledger 5,000: owed.

    We owe 5,000 and have 10,000 paid ahead -- never 'Rs 5,000 advance'.
    """
    db["vendors"].insert_many([
        {"vendor_id": V_ADV, "legal_name": "Advance Optics", "trade_name": "Advance Optics"},
        {"vendor_id": V_OWE, "legal_name": "Owed Lens Co", "trade_name": "Owed Lens Co"},
    ])
    db["vendor_bills"].insert_many([
        {"bill_id": "BA", "vendor_id": V_ADV, "store_id": DHN, "bill_number": "BA",
         "bill_date": "2026-08-01", "due_date": "2026-08-31", "total_amount": 1000.0,
         "total": 1000.0, "status": "PAID"},
        {"bill_id": "BB", "vendor_id": V_OWE, "store_id": DHN, "bill_number": "BB",
         "bill_date": "2026-08-10", "due_date": "2026-09-09", "total_amount": 5000.0,
         "total": 5000.0, "status": "OUTSTANDING"},
    ])
    db["vendor_payments"].insert_one(
        {"payment_id": "PA", "vendor_id": V_ADV, "bill_id": None, "store_id": DHN, "amount": 11000.0,
         "tds_amount": 0.0, "mode": "BANK", "payment_date": "2026-08-02"},
    )


@pytest.fixture
def one_rule(monkeypatch):
    gen = _fresh_db(_seed_one_rule)
    db = next(gen)
    _today(monkeypatch, "2026-10-01")
    yield _make_world(db, monkeypatch)
    next(gen, None)


def test_r6_one_suppliers_advance_never_cancels_another_suppliers_debt(one_rule):
    """Round 3 #1: the report's Total Owed read -5,000 ('Rs 5,000 advance')
    while Rs 5,000 was overdue to Owed Lens Co: V-ADV's advance was netted
    against V-OWE's bill. Owed is 5,000 and 10,000 is paid ahead, apart --
    in every month, All stores and the shop alike; each row keeps its own
    signed ledger balance."""
    for month in ("2026-08", "2026-09", "2026-10"):
        for params in ({}, {"store_id": DHN}):
            body = _report(one_rule, ADMIN, month=month, **params)
            totals = body["totals"]
            _open(
                (totals["owed"], totals["advances"]) == (5000.0, 10000.0),
                f"F56: {month} {params or 'all stores'} owes {totals['owed']} with "
                f"{totals.get('advances')} paid ahead; want 5000 owed and 10000 paid ahead",
            )
            rows = _rows(body)
            assert (rows[V_ADV]["owed"], rows[V_OWE]["owed"]) == (-10000.0, 5000.0), rows
    # Each row is that supplier's own ledger, signed.
    for vid in (V_ADV, V_OWE):
        ledger = one_rule.get(f"/vendors/{vid}/ledger", ADMIN).json()["ledger"]
        assert _rows(_report(one_rule, ADMIN, month="2026-09"))[vid]["owed"] == pytest.approx(
            ledger["closing_balance"]
        )
    sep = _report(one_rule, ADMIN, month="2026-09")
    assert (sep["unassigned_owed"], sep["unassigned_advances"]) == (0.0, 0.0)
    assert (_rows(sep)[V_OWE]["next_due_date"], _rows(sep)[V_OWE]["next_due_overdue"]) == ("2026-09-09", True)


# ============================================================================
# Round 6 (review round 3 #3): a closed month's Received does not move when
# its goods later move between our shops, or when the receipt is re-accepted
# ============================================================================

V_MOVE = "V-MOVE"  # PO-R: 3 x P-MOVE at 1000 + 12%, received in Dhanbad on 5 Sep


def _seed_moving(db) -> None:
    """The held receipt (GRN-H, V-HOLD) plus GRN-R: 3 frames received into
    Dhanbad. Its number is a real-shaped one, not its id, so the units are
    known by the number grn_accept stamps on them."""
    _seed_held(db)
    db["vendors"].insert_one({"vendor_id": V_MOVE, "legal_name": "Moving Frames", "trade_name": "Moving Frames"})
    db["purchase_orders"].insert_one({
        "po_id": "PO-R", "po_number": "PO-R", "vendor_id": V_MOVE, "delivery_store_id": DHN,
        "status": "SENT", "total_amount": 3360.0, "sent_at": "2026-09-02T10:00:00",
        "created_at": "2026-09-02T08:00:00",
        "items": [{"product_id": "P-MOVE", "quantity": 3, "unit_price": 1000.0, "tax_rate": 12.0}],
    })
    db["grns"].insert_one({
        "_id": "GRN-R", "grn_id": "GRN-R", "grn_number": "RCPT/BV-DHN-01/2627/0007", "vendor_id": V_MOVE,
        "store_id": DHN, "po_id": "PO-R", "status": "PENDING", "created_at": "2026-09-05T05:00:00",
        "items": [{"product_id": "P-MOVE", "received_qty": 3, "accepted_qty": 3, "rejected_qty": 0}],
    })


@pytest.fixture
def moving(monkeypatch):
    """The real accept engine and the real transfer stock moves
    (transfers._apply_ship_stock_move, then the re-home write _rehome_patch,
    which rewrites a unit's source_type / source_id) over one Mongo."""
    from database.repositories.product_repository import StockRepository

    from api.routers import transfers as transfers_mod

    gen = _fresh_db(_seed_moving)
    db = next(gen)
    world = _make_world(db, monkeypatch)
    spine = _Spine("P-CAT", "P-MOVE")
    monkeypatch.setenv("PM_MIRROR_ENABLED", "")
    stock = lambda: StockRepository(db["stock_units"])  # noqa: E731
    monkeypatch.setattr(vendors_pkg, "get_stock_repository", stock)
    monkeypatch.setattr(vendors_pkg, "get_product_repository", lambda: spine)
    monkeypatch.setattr(transfers_mod, "get_stock_repository", stock)
    monkeypatch.setattr(transfers_mod, "_get_db", lambda: _DBProxy(db))
    monkeypatch.setattr(transfers_mod, "_writeback_units_left", lambda *a, **k: None)
    _freeze_receiving_clock(monkeypatch)
    _today(monkeypatch, "2026-10-05")
    yield world, db, spine
    next(gen, None)


def _accept_receipt(grn_id: str, day_utc: datetime) -> dict:
    import asyncio

    _Clock.at = day_utc
    return asyncio.new_event_loop().run_until_complete(vendors_pkg.accept_grn(grn_id, ADMIN))


def _move(product_id: str, units: int, transfer_id: str) -> list:
    """Ship `units` of a product from Dhanbad and receive them in Pune, through
    the real transfer stock moves. Returns the moved stock ids."""
    from api.routers import transfers as transfers_mod

    transfer = {
        "id": transfer_id, "transfer_number": transfer_id, "from_location_id": DHN, "to_location_id": PUN,
        "items": [{"product_id": product_id, "quantity_requested": units}],
    }
    box.move_units(transfers_mod, transfer)
    return [sid for line in transfer["items"] for sid in line.get("received_stock_ids") or []]


def _received_of(world, vendor: str, month: str, **params) -> float:
    return _rows(_report(world, ADMIN, month=month, **params)).get(vendor, {}).get("received", 0.0)


def test_r6_received_stays_in_its_month_when_the_goods_move_to_another_shop(moving):
    """Round 3 #3: GRN-R put 3 frames into Dhanbad's stock on 5 Sep (3360).
    In October one is moved to Pune: the move rewrites the unit's source to
    the transfer, and September Received fell to 2240 -- then rose back to
    3360 once all three had moved (no unit left naming the receipt, so it
    fell back on accepted_at). A closed month must not move with the goods."""
    world, db, _ = moving
    first = _accept_receipt("GRN-R", datetime(2026, 9, 5, 6, 0, 0))  # 11:30 IST, 5 Sep
    assert (first["grn_status"], first["units_added"]) == ("ACCEPTED", 3), first
    want = {"2026-09": 3360.0, "2026-10": 0.0}

    def received():
        return {m: _received_of(world, V_MOVE, m) for m in want}

    assert received() == want

    moved = _move("P-MOVE", 1, "TR-1")  # October
    assert len(moved) == 1
    unit = db["stock_units"].find_one({"stock_id": moved[0]})
    # The real re-home: the unit no longer names the receipt as its source.
    assert (unit["source_type"], unit["source_id"], unit["store_id"]) == ("TRANSFER", "TR-1", PUN), unit
    _open(received() == want, f"F56: one frame moved to Pune in October, and Received reads {received()}")
    # Dhanbad received the goods; Pune bought nothing from the supplier.
    assert _received_of(world, V_MOVE, "2026-09", store_id=DHN) == pytest.approx(3360.0)
    assert _received_of(world, V_MOVE, "2026-09", store_id=PUN) == 0.0

    assert len(_move("P-MOVE", 2, "TR-2")) == 2
    assert db["stock_units"].count_documents({"product_id": "P-MOVE", "source_type": "GRN"}) == 0
    _open(received() == want, f"F56: all three frames moved to Pune, and Received reads {received()}")
    assert _received_of(world, V_MOVE, "2026-09", store_id=DHN) == pytest.approx(3360.0)


def test_r6_a_re_accept_after_a_move_keeps_septembers_received(moving):
    """Round 3 #3 (with the double-mint): GRN-H put P-CAT into stock on 25
    Sep and held P-NEW. P-CAT is moved to Pune in October; P-NEW is then
    catalogued and the receipt re-accepted on 2 Oct. September fell to 0 and
    October read 3360 (the moved frame plus the unit the re-accept mints
    again for it). September keeps its 1120; October is P-NEW's 2240 -- a
    line never counts more than it accepted."""
    world, db, spine = moving
    first = _accept_receipt("GRN-H", datetime(2026, 9, 25, 6, 0, 0))
    assert (first["grn_status"], first["units_added"]) == ("PARTIALLY_ACCEPTED", 1), first
    assert len(_move("P-CAT", 1, "TR-H")) == 1
    spine.products["P-NEW"] = _catalogued("P-NEW")  # 'Catalog now'
    again = _accept_receipt("GRN-H", datetime(2026, 10, 2, 6, 0, 0))
    assert again["grn_status"] == "ACCEPTED", again
    got = (_received_of(world, V_HOLD, "2026-09"), _received_of(world, V_HOLD, "2026-10"))
    _open(got == (1120.0, 2240.0), f"F56: after a move and a re-accept Received is Sep/Oct {got}, want 1120 / 2240")


# ============================================================================
# DEC05-MONEY-01-SIB1: a piece REJECTED at receiving is the supplier's (it sits
# in quarantine until it goes back), never a purchase put into stock. The
# report reads the receiving engine's own rule (receipt_origin.NOT_REJECTED),
# so Received leaves it out -- it is not merely capped at the line's accepted
# quantity
# ============================================================================

V_REJ = "V-REJ"  # PO-J: 10 x P-REJ at 500 + 5%; GRN-J accepts 8, rejects 2


def _seed_rejects(db) -> None:
    db["vendors"].insert_one({"vendor_id": V_REJ, "legal_name": "Reject Frames", "trade_name": "Reject Frames"})
    db["purchase_orders"].insert_one({
        "po_id": "PO-J", "po_number": "PO-J", "vendor_id": V_REJ, "delivery_store_id": DHN,
        "status": "SENT", "total_amount": 5250.0, "sent_at": "2026-09-02T10:00:00",
        "created_at": "2026-09-02T08:00:00",
        "items": [{"product_id": "P-REJ", "quantity": 10, "unit_price": 500.0, "tax_rate": 5.0}],
    })
    db["grns"].insert_one({
        "_id": "GRN-J", "grn_id": "GRN-J", "grn_number": "RCPT/BV-DHN-01/2627/0031", "vendor_id": V_REJ,
        "store_id": DHN, "po_id": "PO-J", "status": "PENDING", "created_at": "2026-09-25T05:00:00",
        "items": [{
            "product_id": "P-REJ", "received_qty": 10, "accepted_qty": 8, "rejected_qty": 2,
            "rejection_reason": "Scratched lenses", "rejection_disposition": "credit_note", "tallied": True,
        }],
    })


@pytest.fixture
def rejects(monkeypatch):
    """The real accept engine and its rejected-goods handoff (grn_rejections)
    over one Mongo. P-REJ is NOT on the catalogue spine until the test adds it."""
    from database.repositories.product_repository import StockRepository

    gen = _fresh_db(_seed_rejects)
    db = next(gen)
    world = _make_world(db, monkeypatch)
    spine = _Spine()
    monkeypatch.setenv("PM_MIRROR_ENABLED", "")
    monkeypatch.setattr(vendors_pkg, "get_stock_repository", lambda: StockRepository(db["stock_units"]))
    monkeypatch.setattr(vendors_pkg, "get_product_repository", lambda: spine)
    _freeze_receiving_clock(monkeypatch)
    # The rejected-goods handoff stamps its pieces from its own clock binding.
    from api.routers.vendors import grn_rejections

    monkeypatch.setattr(grn_rejections, "datetime", _Clock)
    _today(monkeypatch, "2026-10-05")
    yield world, db, spine
    next(gen, None)


def _rej_received(world) -> tuple:
    return (_received_of(world, V_REJ, "2026-09"), _received_of(world, V_REJ, "2026-10"))


def _rej_pieces(db) -> tuple:
    """(accepted pieces in stock, rejected pieces in custody) of GRN-J, as stored."""
    units = list(db["stock_units"].find({"grn_id": "GRN-J"}))
    rejected = [u for u in units if u.get("receipt_disposition") == "REJECTED"]
    return len(units) - len(rejected), len(rejected)


def test_sib1_rejected_pieces_of_a_held_line_are_not_received(rejects):
    """GRN-J is accepted on 25 Sep with P-REJ not yet catalogued: its 8
    accepted frames are HELD (nothing on the shelf) and its 2 rejected frames
    go into quarantine custody anyway. September read Received Rs 1,050 (2 x
    500 x 1.05) for 2 frames that are going back. On 2 Oct the product is
    catalogued and the 8 go into stock: October read Rs 3,150 (6 frames --
    the 2 earlier rejected pieces used up 2 of the line's 8) instead of
    Rs 4,200, and September kept its Rs 1,050."""
    world, db, spine = rejects
    first = _accept_receipt("GRN-J", datetime(2026, 9, 25, 6, 0, 0))  # 11:30 IST, 25 Sep
    assert (first["grn_status"], first["units_added"], first["quarantined_units"]) == (
        "PARTIALLY_ACCEPTED", 0, 2), first
    assert [(h["product_id"], h["reason"]) for h in first["unresolved_lines"]] == [("P-REJ", "not_catalogued")]
    assert _rej_pieces(db) == (0, 2)
    # Both rejected pieces went into custody on 25 Sep (the month under test).
    assert {business_day(u["created_at"]) for u in db["stock_units"].find({"grn_id": "GRN-J"})} == {"2026-09-25"}
    _open(
        _rej_received(world) == (0.0, 0.0),
        f"DEC05-MONEY-01-SIB1: Received Sep/Oct {_rej_received(world)} with 8 frames held and 2 rejected "
        "(nothing was put into stock: want 0 / 0)",
    )

    spine.products["P-REJ"] = _catalogued("P-REJ")  # 'Catalog now'
    again = _accept_receipt("GRN-J", datetime(2026, 10, 2, 6, 0, 0))
    assert (again["grn_status"], again["units_added"]) == ("ACCEPTED", 8), again
    assert _rej_pieces(db) == (8, 2)
    _open(
        _rej_received(world) == (0.0, 4200.0),
        f"DEC05-MONEY-01-SIB1: after the 8 went into stock on 2 Oct Received is Sep/Oct {_rej_received(world)} "
        "(want 0 / 4200 = 8 x 500 x 1.05)",
    )
    assert _received_of(world, V_REJ, "2026-10", store_id=DHN) == pytest.approx(4200.0)
    assert _received_of(world, V_REJ, "2026-10", store_id=PUN) == 0.0

    # A repeat accept is refused and adds nothing: no piece, no rupee, in either month.
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as refused:
        _accept_receipt("GRN-J", datetime(2026, 10, 3, 6, 0, 0))
    assert refused.value.status_code == 400
    assert _rej_pieces(db) == (8, 2)
    assert _rej_received(world) == (0.0, 4200.0)


def test_sib1_accepted_and_rejected_minted_together_count_the_accepted(rejects):
    """The control: P-REJ is catalogued before the accept, so the 8 accepted
    frames and the 2 rejected ones are minted in the same accept. Received is
    the 8 (Rs 4,200) in September, with or without the rule. The accepted
    pieces carry no receipt_disposition at all -- as every piece minted before
    the field existed -- and still count."""
    world, db, spine = rejects
    spine.products["P-REJ"] = _catalogued("P-REJ")
    first = _accept_receipt("GRN-J", datetime(2026, 9, 25, 6, 0, 0))
    assert (first["grn_status"], first["units_added"], first["quarantined_units"]) == ("ACCEPTED", 8, 2), first
    assert _rej_pieces(db) == (8, 2)
    assert db["stock_units"].count_documents({"grn_id": "GRN-J", "receipt_disposition": {"$exists": True}}) == 2
    assert _rej_received(world) == (4200.0, 0.0)
    # An accepted frame quarantined LATER is still a purchase we received.
    db["stock_units"].update_one(
        {"grn_id": "GRN-J", "receipt_disposition": {"$exists": False}}, {"$set": {"status": "QUARANTINED"}})
    assert _rej_received(world) == (4200.0, 0.0)
