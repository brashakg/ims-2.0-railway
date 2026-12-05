"""
IMS 2.0 -- THE PHYSICAL STOCK COUNT MUST ACTUALLY COUNT
=======================================================
Lifecycle audit finding S2 / seam 2. Before this suite the counting screen
started a session and completed it with nothing in between, so completion ran
over an empty list and told the counter "Variance: 0%". Every count the
business had ever run reported a perfect shelf.

What is proved here, against the REAL inventory router over a REAL Mongo
(CI service container; an in-memory mongomock engine on a dev box without one)
-- nothing under test is stubbed:

  * COMPLETING AN EMPTY COUNT IS REFUSED (400). A session with no recorded
    lines is not a count, and must never report a variance at all.
  * A COUNTED QUANTITY IS PERSISTED by the scan door the count sheet uses --
    the SET and the COUNT are both asserted on the stored document.
  * A REAL DISCREPANCY IS REPORTED IN UNITS AND IN RUPEES, per line and in
    total, valued at the product's cost.
  * A UNIT SOLD MID-COUNT IS NEVER WRITTEN OFF: the write-off is conditional
    on the unit still being AVAILABLE at the instant of the write, and the
    shortfall is reported honestly instead of destroying a live sale.
  * A STORE MANAGER CANNOT WRITE OFF (owner ruling 2026-08-25 #8: write-offs
    are ADMIN / SUPERADMIN only, at every value).
  * THE SAME COUNT CANNOT BE CORRECTED TWICE -- no double write-off.
  * SHRINKAGE ROWS CARRY A RUPEE VALUE.

Run: JWT_SECRET_KEY=test python -m pytest backend/tests/test_stock_count_lifecycle.py -q

No emoji (Windows cp1252).
"""

from __future__ import annotations

import os
import sys
import secrets
import uuid
from datetime import datetime
from typing import Any, Dict

os.environ.setdefault("JWT_SECRET_KEY", "test-secret-key-for-unit-tests")
os.environ.setdefault("ENVIRONMENT", "test")
os.environ.setdefault("MONGODB_URI", "")

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from api.routers import inventory as inv_mod  # noqa: E402
from api.routers.auth import get_current_user  # noqa: E402

STORE = "ST-COUNT"


# ============================================================================
# Engine: the real Mongo CI runs against; mongomock only as a dev-box fallback
# ============================================================================


@pytest.fixture(scope="module")
def mongo_db():
    from pymongo import MongoClient

    uri = (
        os.getenv("MONGODB_URL")
        or os.getenv("MONGODB_URI")
        or "mongodb://localhost:27017"
    )
    db_name = f"ims_test_count_{uuid.uuid4().hex[:8]}"
    try:
        client = MongoClient(uri, serverSelectionTimeoutMS=2000)
        client.server_info()
    except Exception:
        try:
            import mongomock
        except ImportError:
            pytest.skip("no Mongo and no mongomock available")
            return None
        client = mongomock.MongoClient()
    db = client[db_name]
    try:
        yield db
    finally:
        try:
            client.drop_database(db_name)
        except Exception:
            pass
        client.close()


class _DBProxy:
    def __init__(self, db):
        self._db = db
        self.is_connected = True

    def get_collection(self, name):
        return self._db[name]

    def __getattr__(self, name):
        return self._db[name]


def _client(mongo_db, monkeypatch, roles, user_id="u-count"):
    """A TestClient over the REAL inventory router bound to the given engine."""
    from database.repositories.product_repository import (
        ProductRepository,
        StockRepository,
    )

    proxy = _DBProxy(mongo_db)
    monkeypatch.setattr(inv_mod, "_get_db", lambda: proxy)
    monkeypatch.setattr(
        inv_mod,
        "get_stock_repository",
        lambda: StockRepository(mongo_db["stock_units"]),
    )
    monkeypatch.setattr(
        inv_mod,
        "get_product_repository",
        lambda: ProductRepository(mongo_db["products"]),
    )

    app = FastAPI()
    app.include_router(inv_mod.router, prefix="/inventory")

    async def _user():
        return {
            "user_id": user_id,
            "username": "counter",
            "roles": list(roles),
            "store_ids": [STORE],
            "active_store_id": STORE,
        }

    app.dependency_overrides[get_current_user] = _user
    return TestClient(app)


@pytest.fixture
def admin_client(mongo_db, monkeypatch):
    return _client(mongo_db, monkeypatch, ["ADMIN"])


@pytest.fixture
def manager_client(mongo_db, monkeypatch):
    return _client(mongo_db, monkeypatch, ["STORE_MANAGER"])


# ============================================================================
# Seed helpers -- shapes copied from the live collections
# ============================================================================


def _seed_product(mongo_db, cost: float = 2000.0, **over: Any) -> str:
    pid = over.pop("product_id", f"PRD-{uuid.uuid4().hex[:8]}")
    doc: Dict[str, Any] = {
        "_id": pid,
        "product_id": pid,
        "sku": f"SKU-{pid[-6:]}",
        "brand": "Ray-Ban",
        "model": "RB3025",
        "category": "SUNGLASS",
        "mrp": 5000.0,
        "cost_price": cost,
        "is_active": True,
    }
    doc.update(over)
    mongo_db["products"].insert_one(doc)
    return pid


def _seed_units(mongo_db, product_id: str, n: int, store_id: str = STORE):
    """n serialized AVAILABLE units, returning their barcodes."""
    barcodes = []
    for i in range(n):
        bc = f"BV{secrets.token_hex(5).upper()}"  # minted shape: upper case, no hyphen
        mongo_db["stock_units"].insert_one(
            {
                "stock_id": f"STK-{uuid.uuid4().hex[:8]}",
                "product_id": product_id,
                "store_id": store_id,
                "barcode": bc,
                "status": "AVAILABLE",
                "quantity": 1,
                "location_code": "DEFAULT",
                "created_at": f"2026-01-0{i + 1}T00:00:00",
            }
        )
        barcodes.append(bc)
    return barcodes


def _start(client) -> str:
    r = client.post("/inventory/stock-count/start", json={})
    assert r.status_code == 200, r.text
    return r.json()["count_id"]


def _scan(client, count_id: str, barcode: str):
    """One piece through the scan door."""
    return client.post(
        "/inventory/stock-count-scan", json={"barcode": barcode, "count_id": count_id}
    )


def _type_for(client, mongo_db, count_id: str, barcode: str, n: int):
    """Type `n` for the style this barcode belongs to (pieces with no label)."""
    pid = mongo_db["stock_units"].find_one({"barcode": barcode})["product_id"]
    return client.post(
        f"/inventory/stock-count/{count_id}/items",
        json={"product_id": pid, "counted_quantity": n},
    )


def _complete(client, count_id: str) -> dict:
    r = client.post(f"/inventory/stock-count/{count_id}/complete", json={})
    assert r.status_code == 200, r.text
    return r.json()


# ============================================================================
# 1. THE LIE: completing a count where nothing was recorded
# ============================================================================


def test_completing_a_count_with_nothing_recorded_is_refused(admin_client):
    """The count sheet used to answer "Variance: 0%" for a shelf nobody read."""
    count_id = _start(admin_client)

    r = admin_client.post(f"/inventory/stock-count/{count_id}/complete", json={})

    assert r.status_code == 400, (
        "an empty count must be REFUSED, not reported as a perfect result; "
        f"got {r.status_code} {r.text}"
    )
    body = r.json()
    assert "counted" in body["detail"].lower()
    # and it must NOT report a variance of any kind
    assert "variance_percentage" not in body


def test_an_empty_count_stays_open_after_the_refusal(admin_client, mongo_db):
    """A refused completion must not have half-closed the session."""
    count_id = _start(admin_client)
    admin_client.post(f"/inventory/stock-count/{count_id}/complete", json={})

    doc = mongo_db["stock_counts"].find_one({"count_id": count_id})
    assert doc["status"] == "in_progress"
    assert doc.get("completed_at") is None
    assert doc.get("variances") == []


# ============================================================================
# 2. EACH SCAN IS ONE PIECE (owner ruling S1)
# ============================================================================
# The scan door used to take a typed "physical count" with every scan and
# WRITE IT OVER the style's line: scan one frame and type 3, scan another and
# type 1, and the shop "had" 1. A scan is now one piece; the same label
# scanned twice is still one piece; a typed number (for pieces with no label)
# is a separate answer that a scan never overwrites.


def test_each_scan_adds_one_piece_and_a_repeat_scan_adds_none(admin_client, mongo_db):
    pid = _seed_product(mongo_db)
    barcodes = _seed_units(mongo_db, pid, 5)
    count_id = _start(admin_client)

    first = _scan(admin_client, count_id, barcodes[0])
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["recorded"] is True and body["added"] is True
    assert body["pieces_scanned"] == 1
    # BLIND COUNT (owner ruling 2026-08-25): nothing the books expect.
    assert "system_count" not in body
    assert "variance" not in body
    assert "physical_count" not in body

    _scan(admin_client, count_id, barcodes[1])
    again = _scan(admin_client, count_id, barcodes[0].lower())  # same label, typed
    assert again.json()["added"] is False, "the same piece twice is one piece"
    assert again.json()["pieces_scanned"] == 2

    doc = mongo_db["stock_counts"].find_one({"count_id": count_id})
    assert [sc["barcode"] for sc in doc["scans"]] == barcodes[:2]
    assert doc["items_counted"] == 1, "one style answered"

    body = _complete(admin_client, count_id)
    line = body["variances"][0]
    assert line["scanned_quantity"] == 2
    assert line["physical_quantity"] == 2, "two pieces scanned = two counted"
    assert body["shrinkage_units"] == 3


def test_a_scan_never_replaces_a_typed_quantity(admin_client, mongo_db):
    """One piece of this style has no label: the counter types 1. Scanning the
    other two adds to it -- and re-typing corrects only the typed part."""
    pid = _seed_product(mongo_db)
    barcodes = _seed_units(mongo_db, pid, 4)
    count_id = _start(admin_client)

    assert _type_for(admin_client, mongo_db, count_id, barcodes[0], 1).status_code == 200
    _scan(admin_client, count_id, barcodes[0])
    _scan(admin_client, count_id, barcodes[1])
    _type_for(admin_client, mongo_db, count_id, barcodes[0], 2)  # re-typed

    doc = mongo_db["stock_counts"].find_one({"count_id": count_id})
    assert len(doc["scans"]) == 2, "re-typing must not erase a scan"
    assert doc["items"][0]["typed_quantity"] == 2
    line = _complete(admin_client, count_id)["variances"][0]
    assert line["scanned_quantity"] == 2
    assert line["typed_quantity"] == 2
    assert line["physical_quantity"] == 4


def test_a_scan_carrying_a_number_is_refused_inside_a_session(admin_client, mongo_db):
    """The old door: barcode + "physical_count". Refused, never silently used
    or silently ignored, and nothing is recorded."""
    pid = _seed_product(mongo_db)
    barcodes = _seed_units(mongo_db, pid, 4)
    count_id = _start(admin_client)

    r = admin_client.post(
        "/inventory/stock-count-scan",
        json={"barcode": barcodes[0], "physical_count": 3, "count_id": count_id},
    )
    assert r.status_code == 400, r.text
    doc = mongo_db["stock_counts"].find_one({"count_id": count_id})
    assert not doc.get("scans") and not doc.get("items")


def test_a_scan_into_a_completed_session_is_refused(admin_client, mongo_db):
    pid = _seed_product(mongo_db)
    barcodes = _seed_units(mongo_db, pid, 2)
    count_id = _start(admin_client)
    _scan(admin_client, count_id, barcodes[0])
    _complete(admin_client, count_id)

    r = _scan(admin_client, count_id, barcodes[1])
    assert r.status_code == 400
    assert "not in progress" in r.json()["detail"].lower()


class _SaveLandsMidFinish:
    """The REAL stock_counts collection, except -- between Finish reading the
    session and closing it -- one REAL save runs: the very function the scan
    door / the typed door calls (`_record_scan` / `_record_typed`), against
    the unpatched collection. Nothing about the save is imitated, so if a
    save stops bumping the revision, Finish closes over it and the test goes
    red (the round-1 harness bumped the revision itself: hollow)."""

    def __init__(self, coll, save):
        self._c = coll
        self._save = save
        self.fired = False

    def find_one(self, flt, *args, **kwargs):
        doc = self._c.find_one(flt, *args, **kwargs)
        if not self.fired and doc and doc.get("status") == "in_progress":
            self.fired = True
            self._save(dict(doc))
        return doc

    def __getattr__(self, name):
        return getattr(self._c, name)


def _finish_with_a_save_in_the_window(admin_client, mongo_db, monkeypatch, count_id, save):
    racing = _SaveLandsMidFinish(mongo_db["stock_counts"], save)
    real_get = _DBProxy(mongo_db).get_collection

    class _Proxy:
        is_connected = True

        def get_collection(self, name):
            return racing if name == "stock_counts" else real_get(name)

        def __getattr__(self, name):
            return real_get(name)

    monkeypatch.setattr(inv_mod, "_get_db", lambda: _Proxy())
    r = admin_client.post(f"/inventory/stock-count/{count_id}/complete", json={})
    monkeypatch.setattr(inv_mod, "_get_db", lambda: _DBProxy(mongo_db))
    assert racing.fired, "the harness must actually have landed the save"
    return r


def test_a_piece_scanned_while_finishing_is_never_dropped(
    admin_client, mongo_db, monkeypatch
):
    from api.routers.inventory.stock_count import _record_scan

    pid = _seed_product(mongo_db)
    barcodes = _seed_units(mongo_db, pid, 2)
    count_id = _start(admin_client)
    _scan(admin_client, count_id, barcodes[0])
    late = mongo_db["stock_units"].find_one({"barcode": barcodes[1]})

    r = _finish_with_a_save_in_the_window(
        admin_client, mongo_db, monkeypatch, count_id,
        lambda doc: _record_scan(_DBProxy(mongo_db), doc, unit=late,
                                 product_name="", sku="", user_id="u-late"),
    )
    assert r.status_code == 409, r.text
    body = _complete(admin_client, count_id)
    assert body["shrinkage_units"] == 0, "the late piece was counted, not lost"


def test_every_real_save_moves_the_count_revision(admin_client, mongo_db):
    """Finish trusts the revision; so every door that saves an answer must
    move it -- asserted through the real HTTP doors."""
    pid = _seed_product(mongo_db)
    barcodes = _seed_units(mongo_db, pid, 2)
    count_id = _start(admin_client)

    def rev():
        return mongo_db["stock_counts"].find_one({"count_id": count_id})["rev"]

    assert rev() == 0
    _scan(admin_client, count_id, barcodes[0])
    assert rev() == 1, "a scan must move the revision"
    _type_for(admin_client, mongo_db, count_id, barcodes[0], 1)
    assert rev() == 2, "a typed answer for a new style must move the revision"
    _type_for(admin_client, mongo_db, count_id, barcodes[0], 0)
    assert rev() == 3, "re-typing a style must move the revision"
    _scan(admin_client, count_id, barcodes[0])
    assert rev() == 3, "a repeat scan saves nothing and moves nothing"


def test_a_recorded_count_can_then_be_completed(admin_client, mongo_db):
    """End to end: start -> record -> complete now works, where before the
    only reachable path was start -> complete over an empty list."""
    pid = _seed_product(mongo_db)
    barcodes = _seed_units(mongo_db, pid, 3)
    count_id = _start(admin_client)
    _type_for(admin_client, mongo_db, count_id, barcodes[0], 3)

    r = admin_client.post(f"/inventory/stock-count/{count_id}/complete", json={})
    assert r.status_code == 200, r.text
    assert r.json()["items_counted"] == 1


# ============================================================================
# 3. THE VARIANCE IS REAL, AND IT IS IN RUPEES
# ============================================================================


def test_a_real_discrepancy_is_reported_in_units_and_in_rupees(admin_client, mongo_db):
    """Two frames short at Rs 2,000 cost is "2 short, Rs 4,000" -- per line
    and in total. "Variance: 0%" over an empty list was the whole defect."""
    pid = _seed_product(mongo_db, cost=2000.0)
    barcodes = _seed_units(mongo_db, pid, 5)
    count_id = _start(admin_client)

    _type_for(admin_client, mongo_db, count_id, barcodes[0], 3)
    r = admin_client.post(f"/inventory/stock-count/{count_id}/complete", json={})
    assert r.status_code == 200, r.text
    body = r.json()

    assert body["shrinkage_units"] == 2, "two frames are missing"
    assert body["shrinkage_value"] == 4000.0, "and they are worth Rs 4,000 at cost"
    assert body["overage_units"] == 0
    assert body["overage_value"] == 0.0

    line = body["variances"][0]
    assert line["system_quantity"] == 5
    assert line["physical_quantity"] == 3
    assert line["variance"] == -2
    assert line["unit_cost"] == 2000.0
    assert line["variance_value"] == -4000.0

    doc = mongo_db["stock_counts"].find_one({"count_id": count_id})
    assert doc["shrinkage_value"] == 4000.0, "and it is PERSISTED, not just returned"


def test_a_line_with_no_cost_price_is_flagged_not_valued_at_zero(
    admin_client, mongo_db
):
    """Rs 0 must never be allowed to read as "nothing was lost"."""
    pid = _seed_product(mongo_db, cost=0)
    mongo_db["products"].update_one(
        {"_id": pid}, {"$unset": {"cost_price": "", "landed_cost": ""}}
    )
    barcodes = _seed_units(mongo_db, pid, 4)
    count_id = _start(admin_client)

    _type_for(admin_client, mongo_db, count_id, barcodes[0], 1)
    body = admin_client.post(
        f"/inventory/stock-count/{count_id}/complete", json={}
    ).json()

    assert body["shrinkage_units"] == 3
    assert body["shrinkage_value"] == 0.0
    assert (
        body["lines_without_cost"] == 1
    ), "a rupee total built from products with no cost must say so"


def test_an_overage_is_reported_separately_and_valued(admin_client, mongo_db):
    pid = _seed_product(mongo_db, cost=1500.0)
    barcodes = _seed_units(mongo_db, pid, 2)
    count_id = _start(admin_client)

    _type_for(admin_client, mongo_db, count_id, barcodes[0], 5)
    body = admin_client.post(
        f"/inventory/stock-count/{count_id}/complete", json={}
    ).json()

    assert body["overage_units"] == 3
    assert body["overage_value"] == 4500.0
    assert body["shrinkage_units"] == 0


# ============================================================================
# 4. THE CORRECTION STEP -- who may run it, and what it must never touch
# ============================================================================


def _counted_short(client, mongo_db, *, on_hand: int, counted: int, cost=2000.0):
    """A completed count that found `on_hand - counted` units missing."""
    pid = _seed_product(mongo_db, cost=cost)
    barcodes = _seed_units(mongo_db, pid, on_hand)
    count_id = _start(client)
    for bc in barcodes[:counted]:  # the pieces found; barcodes[counted:] are not
        assert _scan(client, count_id, bc).status_code == 200
    assert (
        client.post(f"/inventory/stock-count/{count_id}/complete", json={}).status_code
        == 200
    )
    return pid, count_id, barcodes


def test_a_store_manager_cannot_write_off_missing_stock(
    admin_client, manager_client, mongo_db
):
    """Owner ruling 2026-08-25 (#8): ADMIN / SUPERADMIN only, at every value."""
    pid, count_id, _ = _counted_short(admin_client, mongo_db, on_hand=5, counted=3)

    r = manager_client.post(f"/inventory/stock-count/{count_id}/reconcile", json={})

    assert (
        r.status_code == 403
    ), f"a store manager must not be able to destroy stock; got {r.status_code}"
    assert (
        mongo_db["stock_units"].count_documents(
            {"product_id": pid, "status": "AVAILABLE"}
        )
        == 5
    ), "and nothing may have been voided by the refused call"
    assert mongo_db["stock_shrinkage"].count_documents({"count_id": count_id}) == 0


def test_a_unit_sold_during_the_count_is_never_written_off(admin_client, mongo_db):
    """The write-off may only take pieces that have not moved since the count.
    Missing pieces barcodes[3] and [4]; [3] is sold before the admin gets to
    it. [3] stays SOLD, only [4] is written off, and the gap is reported."""
    pid, count_id, barcodes = _counted_short(
        admin_client, mongo_db, on_hand=5, counted=3
    )
    mongo_db["stock_units"].update_one(
        {"barcode": barcodes[3]}, {"$set": {"status": "SOLD", "sold_at": "2026-08-25"}}
    )

    r = admin_client.post(f"/inventory/stock-count/{count_id}/reconcile", json={})
    assert r.status_code == 200, r.text
    body = r.json()

    status = {u["barcode"]: u["status"] for u in mongo_db["stock_units"].find({"product_id": pid})}
    assert status[barcodes[3]] == "SOLD", "a sold unit must never be voided from under the sale"
    assert status[barcodes[4]] == "VOID"
    assert [status[b] for b in barcodes[:3]] == ["AVAILABLE"] * 3
    assert body["units_voided"] == 1
    assert body["units_not_voided"] == 1


def test_when_the_shelf_moved_too_far_the_shortfall_is_reported_not_forced(
    admin_client, mongo_db
):
    """If there are fewer AVAILABLE units left than the count said were
    missing, the write-off takes what it can and SAYS what it could not."""
    pid, count_id, barcodes = _counted_short(
        admin_client, mongo_db, on_hand=5, counted=1
    )  # 4 missing

    # Everything but one unit leaves the shelf before the manager gets to it.
    for bc in barcodes[:4]:
        mongo_db["stock_units"].update_one(
            {"barcode": bc}, {"$set": {"status": "SOLD"}}
        )

    body = admin_client.post(
        f"/inventory/stock-count/{count_id}/reconcile", json={}
    ).json()

    assert body["units_voided"] == 1
    assert body["units_not_voided"] == 3, "and the gap is reported, not forced"
    row = mongo_db["stock_shrinkage"].find_one({"count_id": count_id})
    assert row["shrinkage_quantity"] == 4
    assert row["units_voided"] == 1
    assert row["units_not_voided"] == 3


def test_the_same_count_cannot_be_written_off_twice(admin_client, mongo_db):
    pid, count_id, _ = _counted_short(admin_client, mongo_db, on_hand=5, counted=3)

    first = admin_client.post(f"/inventory/stock-count/{count_id}/reconcile", json={})
    assert first.status_code == 200, first.text
    assert first.json()["units_voided"] == 2

    second = admin_client.post(f"/inventory/stock-count/{count_id}/reconcile", json={})
    assert second.status_code in (400, 409), second.text

    assert (
        mongo_db["stock_units"].count_documents({"product_id": pid, "status": "VOID"})
        == 2
    ), "a second click must never double the write-off"
    assert mongo_db["stock_shrinkage"].count_documents({"count_id": count_id}) == 1


def test_a_completed_count_cannot_be_completed_again(admin_client, mongo_db):
    _pid, count_id, _ = _counted_short(admin_client, mongo_db, on_hand=5, counted=3)
    r = admin_client.post(f"/inventory/stock-count/{count_id}/complete", json={})
    assert r.status_code == 400
    assert "not in progress" in r.json()["detail"].lower()


# ============================================================================
# 5. THE SHRINKAGE RECORD CARRIES A RUPEE VALUE
# ============================================================================


def test_the_shrinkage_record_carries_a_rupee_value(admin_client, mongo_db):
    """It used to carry units only -- and be read by nothing, anywhere."""
    _pid, count_id, _ = _counted_short(
        admin_client, mongo_db, on_hand=5, counted=3, cost=2500.0
    )

    body = admin_client.post(
        f"/inventory/stock-count/{count_id}/reconcile", json={"notes": "back store"}
    ).json()
    assert body["shrinkage_value_written_off"] == 5000.0

    row = mongo_db["stock_shrinkage"].find_one({"count_id": count_id})
    assert row["unit_cost"] == 2500.0
    assert row["shrinkage_value"] == 5000.0
    assert row["notes"] == "back store"

    # ...and it is readable from the session a manager opens.
    doc = mongo_db["stock_counts"].find_one({"count_id": count_id})
    assert doc["status"] == "reconciled"
    assert doc["shrinkage_value_written_off"] == 5000.0
    assert doc["units_voided"] == 2


def test_every_write_off_names_its_units_on_the_row_and_in_the_ledger(
    admin_client, mongo_db
):
    """E3-5: a write-off is traceable frame by frame -- the shrinkage row lists
    the units it voided and each has its own VOID row in the item ledger."""
    pid, count_id, _ = _counted_short(admin_client, mongo_db, on_hand=4, counted=2)

    r = admin_client.post(f"/inventory/stock-count/{count_id}/reconcile", json={})
    assert r.status_code == 200, r.text

    voided = {
        u["stock_id"]
        for u in mongo_db["stock_units"].find({"product_id": pid, "status": "VOID"})
    }
    assert len(voided) == 2
    row = mongo_db["stock_shrinkage"].find_one({"count_id": count_id})
    assert set(row["voided_stock_ids"]) == voided
    ledger = list(mongo_db["item_events"].find({"source_id": count_id}))
    assert {e["stock_id"] for e in ledger} == voided
    assert {(e["event_type"], e["from_state"], e["to_state"], e["source_type"])
            for e in ledger} == {("void", "AVAILABLE", "VOID", "STOCK_COUNT")}


# ============================================================================
# 4b. THE RACE ITSELF -- a sale landing INSIDE the write-off's window
# ============================================================================


class _SaleLandsMidWriteOff:
    """The REAL stock_units collection, except one sale lands in the window
    between the write-off reading its candidates and writing them.

    Nothing about the subject is faked -- only the timing of a POS sale, which
    is otherwise impossible to schedule from a test. POS claims a unit with an
    atomic find_one_and_update on status=="AVAILABLE", so this is exactly the
    interleaving that happens on a busy counter.
    """

    def __init__(self, coll, barcode):
        self._c = coll
        self._bc = barcode
        self.sale_landed = False

    def aggregate(self, *args, **kwargs):
        docs = list(self._c.aggregate(*args, **kwargs))
        if not self.sale_landed:
            self._c.update_one(
                {"barcode": self._bc},
                {"$set": {"status": "SOLD", "sold_at": "2026-08-25T12:00:00"}},
            )
            self.sale_landed = True
        return docs

    def __getattr__(self, name):
        return getattr(self._c, name)


def test_a_sale_landing_mid_write_off_survives_the_write_off(
    admin_client, mongo_db, monkeypatch
):
    """The candidate list is already stale by the time it is written. The
    write must re-check AVAILABLE, lose the race, and leave the sale alone."""
    pid, count_id, barcodes = _counted_short(
        admin_client, mongo_db, on_hand=4, counted=2
    )  # barcodes[2] and barcodes[3] were not found

    racing = _SaleLandsMidWriteOff(mongo_db["stock_units"], barcodes[2])
    real_get = _DBProxy(mongo_db).get_collection

    class _Proxy:
        is_connected = True

        def get_collection(self, name):
            return racing if name == "stock_units" else real_get(name)

        def __getattr__(self, name):
            return real_get(name)

    monkeypatch.setattr(inv_mod, "_get_db", lambda: _Proxy())

    body = admin_client.post(
        f"/inventory/stock-count/{count_id}/reconcile", json={}
    ).json()

    assert racing.sale_landed, "the harness must actually have landed the sale"
    sold = mongo_db["stock_units"].find_one({"barcode": barcodes[2]})
    assert (
        sold["status"] == "SOLD"
    ), "the frame the customer just bought was written off from under the sale"
    assert "voided_at" not in sold

    assert body["units_voided"] == 1, "only the unit still on the shelf may go"
    assert body["units_not_voided"] == 1, "and the gap must be reported"
    assert (
        mongo_db["stock_units"].count_documents({"product_id": pid, "status": "VOID"})
        == 1
    )


class _OtherManagerClicksFirst:
    """The REAL stock_counts collection, except a SECOND write-off claims the
    count between this caller's status read and its writes.

    Only the timing is arranged; both callers run the real handler. This is a
    double-click on the write-off button, or two managers on two terminals --
    the check-then-act window that let one shortfall be written off twice.
    """

    def __init__(self, coll):
        self._c = coll
        self.fired = False

    def find_one(self, flt, *args, **kwargs):
        doc = self._c.find_one(flt, *args, **kwargs)
        if not self.fired and doc and doc.get("status") == "completed":
            self.fired = True
            self._c.update_one(
                {"count_id": doc["count_id"], "status": "completed"},
                {"$set": {"status": "reconciling"}},
            )
        return doc

    def __getattr__(self, name):
        return getattr(self._c, name)


def test_a_second_write_off_landing_mid_flight_takes_no_stock(
    admin_client, mongo_db, monkeypatch
):
    """The status this caller read is already stale. It must claim the count
    atomically and stand down, not write off the same shortfall again."""
    pid, count_id, _ = _counted_short(admin_client, mongo_db, on_hand=5, counted=3)

    racing = _OtherManagerClicksFirst(mongo_db["stock_counts"])
    real_get = _DBProxy(mongo_db).get_collection

    class _Proxy:
        is_connected = True

        def get_collection(self, name):
            return racing if name == "stock_counts" else real_get(name)

        def __getattr__(self, name):
            return real_get(name)

    monkeypatch.setattr(inv_mod, "_get_db", lambda: _Proxy())

    r = admin_client.post(f"/inventory/stock-count/{count_id}/reconcile", json={})

    assert racing.fired, "the harness must actually have raced this caller"
    assert (
        r.status_code == 409
    ), f"a write-off already in flight must be stood down; got {r.status_code}"
    assert (
        mongo_db["stock_units"].count_documents({"product_id": pid, "status": "VOID"})
        == 0
    ), "the losing caller destroyed stock the winner is already destroying"
    assert mongo_db["stock_shrinkage"].count_documents({"count_id": count_id}) == 0


# ============================================================================
# 6. A FRAME SOLD WHILE THE COUNT IS OPEN IS NOT MISSING
# ============================================================================
# The session snapshots on-hand when it OPENS. A frame sold at the till before
# the counter reaches that shelf leaves the shelf one short of the snapshot,
# so an honest count read as a shortage and the write-off then VOIDED a real,
# sellable frame -- and under the owner's block-the-oversell ruling that
# destroyed frame goes on to refuse a genuine sale.
#
# The fix is clock-free on purpose (comparing the till's local-naive
# `sold_at` against the count's UTC ISO string is the BUG-104 mixed-clock
# trap): at completion the snapshot is compared against LIVE on-hand, and any
# line whose on-hand moved is flagged and left out of the shortage.


def _sell_one_at_the_till(mongo_db, product_id: str, store_id: str = STORE):
    """Claim one unit exactly the way POS does: an atomic find_one_and_update
    on status == AVAILABLE, stamping the till's local-naive `sold_at`."""
    return mongo_db["stock_units"].find_one_and_update(
        {"product_id": product_id, "store_id": store_id, "status": "AVAILABLE"},
        {"$set": {"status": "SOLD", "sold_at": datetime.now()}},
    )


def test_a_frame_sold_while_the_count_is_open_is_not_reported_as_missing(
    admin_client, mongo_db
):
    """5 on the books, one sold at the till while the session is open, the
    counter honestly counts the 4 on the shelf. Nothing is missing."""
    pid = _seed_product(mongo_db, cost=1450.0)
    barcodes = _seed_units(mongo_db, pid, 5)
    count_id = _start(admin_client)

    assert _sell_one_at_the_till(mongo_db, pid) is not None

    _type_for(admin_client, mongo_db, count_id, barcodes[4], 4)
    body = admin_client.post(
        f"/inventory/stock-count/{count_id}/complete", json={}
    ).json()

    assert body["shrinkage_units"] == 0, (
        "a frame sold during the count is not a missing frame; "
        f"got {body['shrinkage_units']} short worth Rs {body['shrinkage_value']}"
    )
    assert body["shrinkage_value"] == 0.0
    assert body["lines_moved_during_count"] == 1
    line = body["variances"][0]
    assert line["moved_during_count"] is True
    assert line["system_quantity"] == 5, "what the books said when the count opened"
    assert line["system_quantity_now"] == 4, "what the books say now"


def test_the_write_off_never_destroys_a_frame_that_moved_during_the_count(
    admin_client, mongo_db
):
    """The end of the same day: an ADMIN presses write-off anyway. The frame
    the shop still owns must survive -- 4 available before, 4 after."""
    pid = _seed_product(mongo_db, cost=1450.0)
    barcodes = _seed_units(mongo_db, pid, 5)
    count_id = _start(admin_client)
    _sell_one_at_the_till(mongo_db, pid)
    _type_for(admin_client, mongo_db, count_id, barcodes[4], 4)
    admin_client.post(f"/inventory/stock-count/{count_id}/complete", json={})

    r = admin_client.post(f"/inventory/stock-count/{count_id}/reconcile", json={})
    assert r.status_code == 200, r.text
    body = r.json()

    assert body["units_voided"] == 0, "there was nothing missing to write off"
    assert body["lines_skipped_moved"] == 1
    assert (
        mongo_db["stock_units"].count_documents(
            {"product_id": pid, "store_id": STORE, "status": "AVAILABLE"}
        )
        == 4
    ), "a good frame was destroyed and can no longer be sold"
    assert mongo_db["stock_shrinkage"].count_documents({"count_id": count_id}) == 0


def test_a_frame_sold_after_its_shelf_was_counted_is_still_not_missing(
    admin_client, mongo_db
):
    """The mirror case the opening snapshot already handled: the counter sees
    all 5, then one sells before Complete. Still nothing missing."""
    pid = _seed_product(mongo_db, cost=1450.0)
    barcodes = _seed_units(mongo_db, pid, 5)
    count_id = _start(admin_client)
    _type_for(admin_client, mongo_db, count_id, barcodes[0], 5)
    _sell_one_at_the_till(mongo_db, pid)

    body = admin_client.post(
        f"/inventory/stock-count/{count_id}/complete", json={}
    ).json()

    assert body["shrinkage_units"] == 0
    assert body["overage_units"] == 0, "and it must not read as a surplus either"


def test_a_genuine_shortage_on_a_shelf_that_never_moved_is_still_written_off(
    admin_client, mongo_db
):
    """The discriminator: suppressing moved lines must not suppress real
    shrinkage on a shelf where nothing was sold."""
    pid, count_id, _ = _counted_short(admin_client, mongo_db, on_hand=5, counted=3)
    body = admin_client.post(
        f"/inventory/stock-count/{count_id}/reconcile", json={}
    ).json()

    assert body["units_voided"] == 2
    assert body["lines_skipped_moved"] == 0
    assert (
        mongo_db["stock_units"].count_documents(
            {"product_id": pid, "status": "AVAILABLE"}
        )
        == 3
    )


# ============================================================================
# 7. HOW MUCH OF THE SHELF WAS ACTUALLY WALKED
# ============================================================================
# The completion guard was only "at least one line". The session has known the
# full expected set since it opened and never compared it, so counting 1
# product out of 400 reported "everything matched" and a stat tile reading
# Rs 0 missing for a shelf nobody walked. A counter gets interrupted; this is
# the lie that will actually happen on a shop floor.
#
# These sessions are scoped to their OWN category so the expected set is
# exactly what the test seeded (the module shares one engine, and a count with
# no category snapshots every product in the store).


def _start_in_own_category(client, mongo_db, *, products: int, units: int = 2):
    """N products in a category of their own, and a session scoped to it."""
    category = f"CAT-{uuid.uuid4().hex[:8]}"
    pids, barcodes = [], {}
    for _ in range(products):
        pid = _seed_product(mongo_db, cost=1000.0, category=category)
        pids.append(pid)
        barcodes[pid] = _seed_units(mongo_db, pid, units)
    r = client.post("/inventory/stock-count/start", json={"category": category})
    assert r.status_code == 200, r.text
    return r.json()["count_id"], pids, barcodes, category


def test_counting_one_product_out_of_four_is_not_everything_matched(
    admin_client, mongo_db
):
    count_id, pids, barcodes, _ = _start_in_own_category(
        admin_client, mongo_db, products=4
    )

    _type_for(admin_client, mongo_db, count_id, barcodes[pids[0]][0], 2)
    body = admin_client.post(
        f"/inventory/stock-count/{count_id}/complete", json={}
    ).json()

    assert body["products_expected"] == 4
    assert body["products_counted"] == 1
    assert body["products_missed"] == 3
    assert body["coverage_percentage"] == 25.0
    assert body["full_count"] is False, (
        "1 of 4 products counted must never report as a full count -- "
        "that is the 'everything matched' lie for a shelf nobody walked"
    )

    doc = mongo_db["stock_counts"].find_one({"count_id": count_id})
    assert doc["coverage_percentage"] == 25.0, "and it is PERSISTED"
    assert doc["full_count"] is False
    assert set(doc["products_not_counted"]) == set(pids[1:])


def test_a_count_that_walked_every_expected_product_reports_a_full_count(
    admin_client, mongo_db
):
    """The discriminator: coverage must still read 100% when it really is."""
    count_id, pids, barcodes, _ = _start_in_own_category(
        admin_client, mongo_db, products=2
    )
    for pid in pids:
        _type_for(admin_client, mongo_db, count_id, barcodes[pid][0], 2)

    body = admin_client.post(
        f"/inventory/stock-count/{count_id}/complete", json={}
    ).json()

    assert body["products_expected"] == 2
    assert body["products_counted"] == 2
    assert body["products_missed"] == 0
    assert body["coverage_percentage"] == 100.0
    assert body["full_count"] is True


def test_counting_something_the_session_never_expected_does_not_inflate_coverage(
    admin_client, mongo_db
):
    """Coverage is how much of the EXPECTED set was walked. A line for a
    product the session never expected is an overage, not coverage."""
    count_id, _pids, _bc, category = _start_in_own_category(
        admin_client, mongo_db, products=2
    )
    stranger = _seed_product(mongo_db, cost=1000.0, category=category)  # none on hand

    r = admin_client.post(
        f"/inventory/stock-count/{count_id}/items",
        json={"product_id": stranger, "counted_quantity": 1},
    )
    assert r.status_code == 200, r.text

    body = admin_client.post(
        f"/inventory/stock-count/{count_id}/complete", json={}
    ).json()

    assert body["products_expected"] == 2
    assert body["products_counted"] == 0, "no expected product was walked"
    assert body["coverage_percentage"] == 0.0
    assert body["full_count"] is False


# ============================================================================
# 8. A STYLE THAT HAS WALKED ENTIRELY CAN STILL BE ANSWERED -- BLIND
# ============================================================================
# If the last piece of a style has gone, so has its label. The counter finds
# the style in the catalogue and types 0. The OPEN session never hands the
# screen a list of styles it expects: that list is the missing list (owner
# ruling S1), and the count is blind until Finish.


def test_an_open_session_lists_no_styles_still_to_find(admin_client, mongo_db):
    count_id, pids, barcodes, _cat = _start_in_own_category(
        admin_client, mongo_db, products=2, units=2
    )
    _scan(admin_client, count_id, barcodes[pids[0]][0])

    r = admin_client.get(f"/inventory/stock-count/{count_id}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert "expected_lines" not in body, "the expected-styles sheet is a missing list"
    assert "system_quantities" not in body
    assert "system_unit_fingerprints" not in body
    assert body["pieces_scanned"] == 1
    assert pids[1] not in r.text, "an unanswered expected style leaked by id"


def test_a_style_with_nothing_left_on_the_shelf_can_be_counted_as_zero(
    admin_client, mongo_db
):
    """Both frames of this style have walked. There is no label to scan, so
    the counter types 0 -- and the two missing pieces are named and taken."""
    count_id, pids, bcs, _cat = _start_in_own_category(
        admin_client, mongo_db, products=1, units=2
    )
    pid = pids[0]

    r = admin_client.post(
        f"/inventory/stock-count/{count_id}/items",
        json={"product_id": pid, "counted_quantity": 0},
    )
    assert r.status_code == 200, r.text
    doc = mongo_db["stock_counts"].find_one({"count_id": count_id})
    assert doc["items"][0]["typed_quantity"] == 0, "a typed zero is an answer"

    body = _complete(admin_client, count_id)
    assert body["shrinkage_units"] == 2
    assert body["shrinkage_value"] == 2000.0
    assert body["full_count"] is True
    assert sorted(m["barcode"] for m in body["variances"][0]["missing_units"]) == sorted(bcs[pid])

    admin_client.post(f"/inventory/stock-count/{count_id}/reconcile", json={})
    assert (
        mongo_db["stock_units"].count_documents(
            {"product_id": pid, "status": "AVAILABLE"}
        )
        == 0
    ), "the two frames that walked are off the books"


# ============================================================================
# 9. WRITING OFF A COUNT MUST NOT ERASE IT FROM THE ACCOUNTABILITY REPORT
# ============================================================================
# /inventory/accountability/shrinkage queried status == "completed" only, and
# the write-off flips the count to "reconciled" -- so the one report that
# names who was responsible for a shelf lost the count the moment the loss was
# confirmed. Nothing ever reached "reconciled" before this branch, so nobody
# had seen it happen.


def test_a_written_off_count_still_names_who_was_responsible(admin_client, mongo_db):
    mongo_db["stock_accountability"].delete_many({"store_id": STORE})
    mongo_db["stock_accountability"].insert_one(
        {
            "store_id": STORE,
            "category": "ALL",
            "staff_id": "u-ravi",
            "staff_name": "Ravi",
        }
    )
    _pid, count_id, _bc = _counted_short(admin_client, mongo_db, on_hand=5, counted=3)

    before = admin_client.get("/inventory/accountability/shrinkage").json()["rows"]
    audit_numbers = {r["audit_number"] for r in before}
    doc = mongo_db["stock_counts"].find_one({"count_id": count_id})
    assert doc["audit_number"] in audit_numbers
    assert [r for r in before if r["audit_number"] == doc["audit_number"]][0][
        "custodian_name"
    ] == "Ravi"

    assert (
        admin_client.post(
            f"/inventory/stock-count/{count_id}/reconcile", json={}
        ).status_code
        == 200
    )

    after = admin_client.get("/inventory/accountability/shrinkage").json()["rows"]
    row = [r for r in after if r["audit_number"] == doc["audit_number"]]
    assert row, (
        "writing off the loss erased the count from the only report that says "
        "who was responsible for that shelf"
    )
    assert row[0]["custodian_name"] == "Ravi"


# ============================================================================
# 10. "reconciling" MUST NOT BE A DEAD END
# ============================================================================
# The write-off voids the units FIRST and writes the shrinkage audit rows
# after. If that insert fails the endpoint 500s (correctly -- a lost audit
# trail for stock just destroyed is worth shouting about), but the count is
# then parked in "reconciling" forever: reconcile 400s ("only completed
# counts"), complete 400s ("not in progress"), and no route resets it.
#
# Re-running the write-off is NOT the answer -- the units are already gone, so
# a retry would void a second set. The stuck count is finished from what the
# write-off ACTUALLY did: the voided units still carry
# void_reason="cycle-count-reconcile:{count_id}".


class _ShrinkageAuditIsDown:
    """The real stock_shrinkage collection, except the first row write fails
    (product_cost.book_stock_loss: one keyed write per line)."""

    def __init__(self, coll):
        self._c = coll
        self.blown = False

    def replace_one(self, *a, **kw):
        if not self.blown:
            self.blown = True
            raise RuntimeError("audit store unavailable")
        return self._c.replace_one(*a, **kw)

    def __getattr__(self, name):
        return getattr(self._c, name)


def _stick_a_count(admin_client, mongo_db, monkeypatch):
    """A count whose write-off destroyed the stock and lost the audit write."""
    pid, count_id, barcodes = _counted_short(
        admin_client, mongo_db, on_hand=5, counted=3
    )
    broken = _ShrinkageAuditIsDown(mongo_db["stock_shrinkage"])
    real_get = _DBProxy(mongo_db).get_collection

    class _Proxy:
        is_connected = True

        def get_collection(self, name):
            return broken if name == "stock_shrinkage" else real_get(name)

        def __getattr__(self, name):
            return real_get(name)

    monkeypatch.setattr(inv_mod, "_get_db", lambda: _Proxy())
    r = admin_client.post(f"/inventory/stock-count/{count_id}/reconcile", json={})
    assert r.status_code == 500, f"a lost audit trail must fail loud; got {r.text}"
    assert broken.blown
    monkeypatch.setattr(inv_mod, "_get_db", lambda: _DBProxy(mongo_db))
    return pid, count_id, barcodes


def test_a_write_off_that_lost_its_audit_write_leaves_the_count_stuck(
    admin_client, mongo_db, monkeypatch
):
    """The precondition, proved rather than assumed."""
    pid, count_id, _bc = _stick_a_count(admin_client, mongo_db, monkeypatch)

    doc = mongo_db["stock_counts"].find_one({"count_id": count_id})
    assert doc["status"] == "reconciling"
    assert (
        mongo_db["stock_units"].count_documents({"product_id": pid, "status": "VOID"})
        == 2
    ), "the stock is already destroyed -- a retry must never void a second set"
    assert mongo_db["stock_shrinkage"].count_documents({"count_id": count_id}) == 0
    # and every other door is shut
    assert (
        admin_client.post(
            f"/inventory/stock-count/{count_id}/reconcile", json={}
        ).status_code
        == 400
    )
    assert (
        admin_client.post(
            f"/inventory/stock-count/{count_id}/complete", json={}
        ).status_code
        == 400
    )


def test_an_admin_can_finish_a_stuck_write_off_without_destroying_more_stock(
    admin_client, mongo_db, monkeypatch
):
    pid, count_id, _bc = _stick_a_count(admin_client, mongo_db, monkeypatch)

    r = admin_client.post(
        f"/inventory/stock-count/{count_id}/reconcile/finish",
        json={"notes": "audit store came back"},
    )
    assert r.status_code == 200, r.text
    body = r.json()

    assert body["units_voided"] == 2, "what the write-off actually took"
    assert body["shrinkage_lines"] == 1
    assert (
        mongo_db["stock_units"].count_documents({"product_id": pid, "status": "VOID"})
        == 2
    ), "finishing the stuck count must never destroy a second set of units"
    assert (
        mongo_db["stock_units"].count_documents(
            {"product_id": pid, "status": "AVAILABLE"}
        )
        == 3
    )

    doc = mongo_db["stock_counts"].find_one({"count_id": count_id})
    assert doc["status"] == "reconciled"
    row = mongo_db["stock_shrinkage"].find_one({"count_id": count_id})
    assert row["units_voided"] == 2
    assert row["shrinkage_value"] == 4000.0, "rebuilt from what was really taken"
    assert row["recovered"] is True


def test_finishing_a_stuck_count_twice_writes_one_audit_trail(
    admin_client, mongo_db, monkeypatch
):
    _pid, count_id, _bc = _stick_a_count(admin_client, mongo_db, monkeypatch)
    admin_client.post(f"/inventory/stock-count/{count_id}/reconcile/finish", json={})

    again = admin_client.post(
        f"/inventory/stock-count/{count_id}/reconcile/finish", json={}
    )
    assert again.status_code == 400
    assert mongo_db["stock_shrinkage"].count_documents({"count_id": count_id}) == 1


def test_a_store_manager_cannot_finish_a_stuck_write_off(
    admin_client, manager_client, mongo_db, monkeypatch
):
    """Owner ruling 2026-08-25 (#8) covers every door onto a write-off."""
    _pid, count_id, _bc = _stick_a_count(admin_client, mongo_db, monkeypatch)

    r = manager_client.post(
        f"/inventory/stock-count/{count_id}/reconcile/finish", json={}
    )
    assert r.status_code == 403
    assert (
        mongo_db["stock_counts"].find_one({"count_id": count_id})["status"]
        == "reconciling"
    )


class _ShrinkageAuditDiesPartWay:
    """The rows are written line by line: the first can land and the second
    fail. The stuck count is then part-audited, and finishing it must not
    write a second row for the product that already has one."""

    def __init__(self, coll):
        self._c = coll
        self.writes = 0
        self.blown = False

    def replace_one(self, *a, **kw):
        self.writes += 1
        if self.writes == 2:
            self.blown = True
            raise RuntimeError("audit store died after the first row")
        return self._c.replace_one(*a, **kw)

    def __getattr__(self, name):
        return getattr(self._c, name)


def test_finishing_a_part_audited_count_does_not_double_the_audit_trail(
    admin_client, mongo_db, monkeypatch
):
    """Two shrinkage lines, the first row written before the audit store
    died. Finishing writes the missing row only."""
    count_id, pids, barcodes, _cat = _start_in_own_category(
        admin_client, mongo_db, products=2, units=3
    )
    for pid in pids:
        _scan(admin_client, count_id, barcodes[pid][0])
    assert (
        admin_client.post(
            f"/inventory/stock-count/{count_id}/complete", json={}
        ).status_code
        == 200
    )

    broken = _ShrinkageAuditDiesPartWay(mongo_db["stock_shrinkage"])
    real_get = _DBProxy(mongo_db).get_collection

    class _Proxy:
        is_connected = True

        def get_collection(self, name):
            return broken if name == "stock_shrinkage" else real_get(name)

        def __getattr__(self, name):
            return real_get(name)

    monkeypatch.setattr(inv_mod, "_get_db", lambda: _Proxy())
    assert (
        admin_client.post(
            f"/inventory/stock-count/{count_id}/reconcile", json={}
        ).status_code
        == 500
    )
    monkeypatch.setattr(inv_mod, "_get_db", lambda: _DBProxy(mongo_db))
    assert broken.blown
    assert mongo_db["stock_shrinkage"].count_documents({"count_id": count_id}) == 1

    body = admin_client.post(
        f"/inventory/stock-count/{count_id}/reconcile/finish", json={}
    ).json()

    assert body["audit_rows_written"] == 1, "only the row that was lost"
    rows = list(mongo_db["stock_shrinkage"].find({"count_id": count_id}))
    assert len(rows) == 2, (
        "the product that already had an audit row was given a second one -- "
        "the loss now reads as twice what was taken"
    )
    assert {r["product_id"] for r in rows} == set(pids)
    assert sum(r["units_voided"] for r in rows) == 4


# ============================================================================
# 10b. DEC05-TALLY-01: the unit's VOID ledger row survives a lost
#      acknowledgement, and Finish restores it exactly once
# ============================================================================


class _VoidAckLost:
    """The real stock_units collection, except the first VOID write COMMITS
    and then raises (the acknowledgement is lost on the wire)."""

    def __init__(self, coll):
        self._c = coll
        self.fired = False

    def update_one(self, q, u, *a, **kw):
        res = self._c.update_one(q, u, *a, **kw)
        if not self.fired and (u.get("$set") or {}).get("status") == "VOID":
            self.fired = True
            from pymongo.errors import AutoReconnect

            raise AutoReconnect("VOID committed, acknowledgement lost")
        return res

    def __getattr__(self, name):
        return getattr(self._c, name)


class _VoidLedgerIsDown:
    """The real item_events collection, except every VOID row insert fails."""

    def __init__(self, coll):
        self._c = coll

    def insert_one(self, doc, *a, **kw):
        if doc.get("event_type") == "void":
            raise RuntimeError("ledger store unavailable")
        return self._c.insert_one(doc, *a, **kw)

    def __getattr__(self, name):
        return getattr(self._c, name)


def _post_with(client, mongo_db, monkeypatch, url, broken: dict):
    """POST with the named collections swapped for broken stand-ins."""
    real_get = _DBProxy(mongo_db).get_collection

    class _Proxy:
        is_connected = True

        def get_collection(self, n):
            return broken[n] if n in broken else real_get(n)

        def __getattr__(self, n):
            return real_get(n)

    monkeypatch.setattr(inv_mod, "_get_db", lambda: _Proxy())
    r = client.post(url, json={})
    monkeypatch.setattr(inv_mod, "_get_db", lambda: _DBProxy(mongo_db))
    return r


def _reconcile_with(admin_client, mongo_db, monkeypatch, count_id, name, broken):
    return _post_with(admin_client, mongo_db, monkeypatch,
                      f"/inventory/stock-count/{count_id}/reconcile", {name: broken})


def _void_events(mongo_db, count_id):
    return list(mongo_db["item_events"].find(
        {"source_id": count_id, "event_type": "void", "to_state": "VOID"}))


def _books(mongo_db, count_id, pid):
    return (
        sorted(u["stock_id"] for u in mongo_db["stock_units"].find({"product_id": pid, "status": "VOID"})),
        sorted((r["product_id"], r["units_voided"], r["shrinkage_value"])
               for r in mongo_db["stock_shrinkage"].find({"count_id": count_id})),
        sorted(e["event_id"] for e in _void_events(mongo_db, count_id)),
    )


@pytest.mark.parametrize("fault", ["void_ack_lost", "ledger_down"])
def test_finish_restores_the_one_void_ledger_row_a_failure_skipped(
    admin_client, mongo_db, monkeypatch, fault
):
    """One identified missing piece at cost 2000. The write-off's VOID lands
    but its ledger row never does (the acknowledgement is lost, or the ledger
    is down). The count stays stuck; Finish -- run by a DIFFERENT admin --
    leaves one VOID unit, one 2000 shrinkage row and exactly one VOID row,
    attributed to the approving admin, dated when the unit was VOIDed.
    Retries add nothing."""
    pid, count_id, barcodes = _counted_short(admin_client, mongo_db, on_hand=2, counted=1)
    if fault == "void_ack_lost":
        r = _reconcile_with(admin_client, mongo_db, monkeypatch, count_id, "stock_units",
                            _VoidAckLost(mongo_db["stock_units"]))
    else:
        r = _reconcile_with(admin_client, mongo_db, monkeypatch, count_id, "item_events",
                            _VoidLedgerIsDown(mongo_db["item_events"]))
    assert r.status_code == 500, "a VOID with no ledger row must fail loud, not report success"
    doc = mongo_db["stock_counts"].find_one({"count_id": count_id})
    assert doc["status"] == "reconciling" and doc["reconciling_by"] == "u-count"
    unit = mongo_db["stock_units"].find_one({"barcode": barcodes[1]})
    assert unit["status"] == "VOID" and not _void_events(mongo_db, count_id)

    finisher = _client(mongo_db, monkeypatch, ["ADMIN"], user_id="u-finisher")
    r = finisher.post(f"/inventory/stock-count/{count_id}/reconcile/finish", json={})
    assert r.status_code == 200, r.text
    voided, rows, events = _books(mongo_db, count_id, pid)
    assert voided == [unit["stock_id"]]
    assert rows == [(pid, 1, 2000.0)]
    ev = _void_events(mongo_db, count_id)
    assert len(ev) == 1
    ev = ev[0]
    assert (ev["stock_id"], ev["store_id"], ev["product_id"], ev["source_type"],
            ev["from_state"], ev["actor_id"]) == (
        unit["stock_id"], STORE, pid, "STOCK_COUNT", "AVAILABLE", "u-count")
    assert ev["payload"]["void_reason"] == f"cycle-count-reconcile:{count_id}"
    assert ev["payload"]["recovered"] is True and ev["payload"]["recovered_by"] == "u-finisher"
    from api.utils.event_time import parse_event_utc

    # dated when the unit was VOIDed, not when Finish ran
    assert abs((parse_event_utc(ev["at"]) - parse_event_utc(unit["voided_at"])).total_seconds()) < 0.01

    before = _books(mongo_db, count_id, pid)
    assert finisher.post(f"/inventory/stock-count/{count_id}/reconcile/finish", json={}).status_code == 400
    assert admin_client.post(f"/inventory/stock-count/{count_id}/reconcile", json={}).status_code == 400
    assert _books(mongo_db, count_id, pid) == before


def test_finish_keeps_the_void_ledger_rows_already_written(admin_client, mongo_db, monkeypatch):
    """Control: the shrinkage write failed AFTER every VOID and its ledger row
    landed. Finish rebuilds the shrinkage row and keeps the rows -- one per
    unit, never a second."""
    pid, count_id, _bc = _stick_a_count(admin_client, mongo_db, monkeypatch)
    before = sorted(e["event_id"] for e in _void_events(mongo_db, count_id))
    assert len(before) == 2
    assert admin_client.post(f"/inventory/stock-count/{count_id}/reconcile/finish", json={}).status_code == 200
    assert sorted(e["event_id"] for e in _void_events(mongo_db, count_id)) == before


def test_a_healthy_write_off_writes_one_void_row_per_unit_and_stamps_the_approver(
    admin_client, mongo_db
):
    pid, count_id, _bc = _counted_short(admin_client, mongo_db, on_hand=3, counted=1)
    assert admin_client.post(f"/inventory/stock-count/{count_id}/reconcile", json={}).status_code == 200
    ev = _void_events(mongo_db, count_id)
    assert len(ev) == 2 and {e["actor_id"] for e in ev} == {"u-count"}
    assert not any((e.get("payload") or {}).get("recovered") for e in ev)
    assert mongo_db["stock_counts"].find_one({"count_id": count_id})["reconciling_by"] == "u-count"


def test_a_recovered_shrinkage_row_is_dated_by_the_approval_not_the_finish(
    admin_client, mongo_db, monkeypatch
):
    """D162: the P&L books the loss on the approval day; a Finish days later
    rebuilds the row with written_off_at = when the units were VOIDed."""
    pid, count_id, _bc = _stick_a_count(admin_client, mongo_db, monkeypatch)
    mongo_db["stock_units"].update_many(
        {"product_id": pid, "status": "VOID"}, {"$set": {"voided_at": "2026-11-20T06:00:00+00:00"}}
    )
    assert admin_client.post(f"/inventory/stock-count/{count_id}/reconcile/finish", json={}).status_code == 200
    row = mongo_db["stock_shrinkage"].find_one({"count_id": count_id})
    assert row["written_off_at"] == "2026-11-20T06:00:00+00:00"
    assert row["recorded_at"] != row["written_off_at"]


class _VoidLedgerBlipsOnce:
    """The real item_events collection, except the FIRST VOID row insert fails."""

    def __init__(self, coll):
        self._c = coll
        self.failed = False

    def insert_one(self, doc, *a, **kw):
        if doc.get("event_type") == "void" and not self.failed:
            self.failed = True
            raise RuntimeError("ledger blip")
        return self._c.insert_one(doc, *a, **kw)

    def __getattr__(self, name):
        return getattr(self._c, name)


def test_a_ledger_blip_never_cuts_an_approved_write_off_short(admin_client, mongo_db, monkeypatch):
    """4 on hand, 1 counted: 3 missing approved. The FIRST unit's VOID ledger
    row fails once. Every approved unit is still written off with its loss
    line; only the count's close is held, and Finish restores the one
    ledger row -- never a count that says 'done' with pieces still on sale."""
    pid, count_id, barcodes = _counted_short(admin_client, mongo_db, on_hand=4, counted=1)
    blip = _VoidLedgerBlipsOnce(mongo_db["item_events"])
    r = _reconcile_with(admin_client, mongo_db, monkeypatch, count_id, "item_events", blip)
    assert blip.failed and r.status_code == 500
    assert mongo_db["stock_counts"].find_one({"count_id": count_id})["status"] == "reconciling"
    statuses = [mongo_db["stock_units"].find_one({"barcode": b})["status"] for b in barcodes]
    assert statuses == ["AVAILABLE", "VOID", "VOID", "VOID"], "a ledger blip left approved pieces on sale"
    voided, rows, events = _books(mongo_db, count_id, pid)
    assert rows == [(pid, 3, 6000.0)] and len(events) == 2

    r = admin_client.post(f"/inventory/stock-count/{count_id}/reconcile/finish", json={})
    assert r.status_code == 200, r.text
    assert r.json()["units_not_voided"] == 0 and r.json()["audit_rows_written"] == 0
    doc = mongo_db["stock_counts"].find_one({"count_id": count_id})
    assert (doc["status"], doc["units_voided"], doc["units_not_voided"]) == ("reconciled", 3, 0)
    voided, rows, events = _books(mongo_db, count_id, pid)
    assert len(voided) == 3 and rows == [(pid, 3, 6000.0)] and len(events) == 3


class _SecondVoidDies:
    """The real stock_units collection, except the SECOND VOID write raises
    before it lands (the write-off is cut short by the stock store itself)."""

    def __init__(self, coll):
        self._c = coll
        self.voids = 0

    def update_one(self, q, u, *a, **kw):
        if (u.get("$set") or {}).get("status") == "VOID":
            self.voids += 1
            if self.voids == 2:
                raise RuntimeError("stock store unavailable")
        return self._c.update_one(q, u, *a, **kw)

    def __getattr__(self, name):
        return getattr(self._c, name)


def test_finish_reports_the_pieces_a_cut_short_write_off_never_reached(
    admin_client, mongo_db, monkeypatch
):
    pid, count_id, _bc = _counted_short(admin_client, mongo_db, on_hand=4, counted=1)
    r = _reconcile_with(admin_client, mongo_db, monkeypatch, count_id, "stock_units",
                        _SecondVoidDies(mongo_db["stock_units"]))
    assert r.status_code == 500
    r = admin_client.post(f"/inventory/stock-count/{count_id}/reconcile/finish", json={})
    assert r.status_code == 200, r.text
    doc = mongo_db["stock_counts"].find_one({"count_id": count_id})
    assert (doc["units_voided"], doc["units_not_voided"]) == (1, 2)
    (item,) = doc["reconciled_items"]
    assert (item["units_voided"], item["units_not_voided"]) == (1, 2)


def test_two_finishes_at_once_book_the_loss_once(admin_client, mongo_db, monkeypatch):
    """Both Finishes read 'no row yet' before either wrote: the keyed write
    (product_cost.book_stock_loss) still leaves ONE row per line."""
    pid, count_id, _bc = _stick_a_count(admin_client, mongo_db, monkeypatch)
    assert admin_client.post(f"/inventory/stock-count/{count_id}/reconcile/finish", json={}).status_code == 200
    first = _books(mongo_db, count_id, pid)
    assert len(first[1]) == 1

    class _StaleRead:
        def __init__(self, coll):
            self._c = coll

        def find(self, *a, **kw):
            return iter(())  # the read the other Finish made, before the row

        def __getattr__(self, name):
            return getattr(self._c, name)

    mongo_db["stock_counts"].update_one({"count_id": count_id}, {"$set": {"status": "reconciling"}})
    real_get = _DBProxy(mongo_db).get_collection
    stale = _StaleRead(mongo_db["stock_shrinkage"])

    class _Proxy:
        is_connected = True

        def get_collection(self, n):
            return stale if n == "stock_shrinkage" else real_get(n)

        def __getattr__(self, n):
            return real_get(n)

    monkeypatch.setattr(inv_mod, "_get_db", lambda: _Proxy())
    r = admin_client.post(f"/inventory/stock-count/{count_id}/reconcile/finish", json={})
    monkeypatch.setattr(inv_mod, "_get_db", lambda: _DBProxy(mongo_db))
    assert r.status_code == 200 and r.json()["audit_rows_written"] == 0
    assert _books(mongo_db, count_id, pid) == first, "the loss was booked twice"


def test_a_finish_racing_the_write_off_never_doubles_the_loss(admin_client, mongo_db):
    """A Finish pressed while the write-off was still running wrote the line
    from the one unit VOIDed so far. The write-off's own row replaces it:
    one row, the full loss, not the part row plus the full row."""
    pid, count_id, _bc = _counted_short(admin_client, mongo_db, on_hand=4, counted=1)
    mongo_db["stock_shrinkage"].insert_one({
        "line_key": f"count:{count_id}:{pid}", "count_id": count_id, "product_id": pid,
        "store_id": STORE, "units_voided": 1, "shrinkage_value": 2000.0, "recovered": True,
        "recorded_at": "2026-12-05T06:00:00+00:00",
    })
    assert admin_client.post(f"/inventory/stock-count/{count_id}/reconcile", json={}).status_code == 200
    (row,) = mongo_db["stock_shrinkage"].find({"count_id": count_id})
    assert (row["units_voided"], row["shrinkage_value"], row.get("recovered")) == (3, 6000.0, None)


def _itc_rows(mongo_db, count_id):
    from api.services import writeoff_itc

    return sorted(map(str, (r for r in mongo_db[writeoff_itc.COLLECTION].find(
        {"source_id": count_id}, {"_id": 0}))))


def test_a_finish_that_cannot_restore_the_ledger_fails_and_the_next_finish_adds_it_once(
    admin_client, mongo_db, monkeypatch
):
    """The register's repeated recovery: the write-off's VOID ledger row did
    not save, Finish is pressed while the ledger is STILL down (500, the count
    stays 'reconciling', nothing new is written), then again once it is back:
    exactly one VOID row, one 2000 loss row, the GST reversal untouched."""
    from api.services import writeoff_itc

    # The piece claimed input credit (the bill lookup is not under test).
    monkeypatch.setattr(writeoff_itc, "_unit_credit", lambda *_a: {
        "bill_id": "PB-1", "gstin": "20AAACZ1111C1ZQ", "entity_id": "ENT-Z",
        **{h: 50.0 for h in writeoff_itc._HEADS}})
    pid, count_id, _bc = _counted_short(admin_client, mongo_db, on_hand=2, counted=1)
    down = _VoidLedgerIsDown(mongo_db["item_events"])
    assert _reconcile_with(admin_client, mongo_db, monkeypatch, count_id, "item_events", down).status_code == 500
    before, itc = _books(mongo_db, count_id, pid), _itc_rows(mongo_db, count_id)
    assert before[1] == [(pid, 1, 2000.0)] and before[2] == [] and len(itc) == 1

    finish = f"/inventory/stock-count/{count_id}/reconcile/finish"
    r = _post_with(admin_client, mongo_db, monkeypatch, finish, {"item_events": down})
    assert r.status_code == 500, r.text
    doc = mongo_db["stock_counts"].find_one({"count_id": count_id})
    assert doc["status"] == "reconciling" and not doc.get("run_token"), "a failed Finish must free the count"
    assert _books(mongo_db, count_id, pid) == before and _itc_rows(mongo_db, count_id) == itc

    r = admin_client.post(finish, json={})
    assert r.status_code == 200, r.text
    voided, rows, events = _books(mongo_db, count_id, pid)
    assert (len(voided), rows, len(events)) == (1, [(pid, 1, 2000.0)], 1)
    assert _itc_rows(mongo_db, count_id) == itc
    assert mongo_db["stock_counts"].find_one({"count_id": count_id})["status"] == "reconciled"


def test_two_finishes_racing_restore_the_void_ledger_row_once(admin_client, mongo_db, monkeypatch):
    """Finish #2 read the count as 'reconciling' and found no VOID row before
    Finish #1 wrote anything. It must not restore the row a second time."""
    pid, count_id, _bc = _counted_short(admin_client, mongo_db, on_hand=2, counted=1)
    assert _reconcile_with(admin_client, mongo_db, monkeypatch, count_id, "stock_units",
                           _VoidAckLost(mongo_db["stock_units"])).status_code == 500
    stale_doc = mongo_db["stock_counts"].find_one({"count_id": count_id})
    assert admin_client.post(f"/inventory/stock-count/{count_id}/reconcile/finish", json={}).status_code == 200
    first = _books(mongo_db, count_id, pid)
    assert len(first[2]) == 1

    class _Stale:
        """The reads Finish #2 made before Finish #1 wrote."""

        def __init__(self, coll, doc):
            self._c, self._doc = coll, doc

        def find_one(self, *a, **kw):
            return dict(self._doc) if self._doc is not None else None

        def __getattr__(self, name):
            return getattr(self._c, name)

    r = _post_with(admin_client, mongo_db, monkeypatch, f"/inventory/stock-count/{count_id}/reconcile/finish", {
        "stock_counts": _Stale(mongo_db["stock_counts"], stale_doc),
        "item_events": _Stale(mongo_db["item_events"], None),
    })
    assert r.status_code == 409, r.text
    assert _books(mongo_db, count_id, pid) == first, "the VOID ledger row was restored twice"


class _VoidLedgerThenFinishThenDown:
    """item_events where, after the 2nd VOID row lands, another admin presses
    Finish; the 3rd VOID row then fails."""

    def __init__(self, coll, press):
        self._c, self._press = coll, press
        self.voids, self.finish_status = 0, None

    def insert_one(self, doc, *a, **kw):
        if doc.get("event_type") == "void":
            self.voids += 1
            if self.voids == 3:
                raise RuntimeError("ledger store unavailable")
            res = self._c.insert_one(doc, *a, **kw)
            if self.voids == 2:
                self.finish_status = self._press()
            return res
        return self._c.insert_one(doc, *a, **kw)

    def __getattr__(self, name):
        return getattr(self._c, name)


def test_a_finish_pressed_while_the_write_off_runs_is_refused(admin_client, mongo_db, monkeypatch):
    """3 missing approved. Mid write-off a second admin presses Finish (the
    screen offers it on every 'reconciling' count), then the 3rd unit's
    ledger row fails. The Finish must not close the count on the 2 pieces
    VOIDed so far: it is refused, and the Finish after the write-off stops
    closes it with all 3 pieces, 3 VOID rows and one 6000 loss row."""
    pid, count_id, _bc = _counted_short(admin_client, mongo_db, on_hand=4, counted=1)
    other = _client(mongo_db, monkeypatch, ["ADMIN"], user_id="u-other")
    finish = f"/inventory/stock-count/{count_id}/reconcile/finish"
    hook = _VoidLedgerThenFinishThenDown(
        mongo_db["item_events"], lambda: other.post(finish, json={}).status_code)
    r = _reconcile_with(admin_client, mongo_db, monkeypatch, count_id, "item_events", hook)
    assert hook.finish_status == 409, "a Finish closed a write-off that was still running"
    assert r.status_code == 500
    assert mongo_db["stock_counts"].find_one({"count_id": count_id})["status"] == "reconciling"

    r = other.post(finish, json={})
    assert r.status_code == 200, r.text
    doc = mongo_db["stock_counts"].find_one({"count_id": count_id})
    assert (doc["status"], doc["units_voided"], doc["units_not_voided"]) == ("reconciled", 3, 0)
    voided, rows, events = _books(mongo_db, count_id, pid)
    assert (len(voided), rows, len(events)) == (3, [(pid, 3, 6000.0)], 3)


def test_a_claim_left_by_a_crashed_write_off_lapses(admin_client, mongo_db, monkeypatch):
    """A write-off whose process died never releases its claim: Finish is
    refused while it is live and runs once it has lapsed."""
    from datetime import timedelta

    pid, count_id, _bc = _stick_a_count(admin_client, mongo_db, monkeypatch)
    live = datetime.utcnow() + timedelta(minutes=5)
    mongo_db["stock_counts"].update_one({"count_id": count_id},
                                        {"$set": {"run_token": "dead", "run_until": live}})
    finish = f"/inventory/stock-count/{count_id}/reconcile/finish"
    assert admin_client.post(finish, json={}).status_code == 409
    mongo_db["stock_counts"].update_one({"count_id": count_id},
                                        {"$set": {"run_until": live - timedelta(minutes=30)}})
    assert admin_client.post(finish, json={}).status_code == 200
    doc = mongo_db["stock_counts"].find_one({"count_id": count_id})
    assert doc["status"] == "reconciled" and "run_token" not in doc


# ============================================================================
# 11. A WRITE-OFF TAKES PIECES, NOT QUANTITIES
# ============================================================================
# The write-off used to accept per-style quantity overrides. It now takes the
# exact pieces the count did not find, so a quantity cannot say which pieces
# to spare. An override is refused -- never silently ignored, which would
# write off more than the admin asked.


def test_a_quantity_override_is_refused_and_nothing_is_written_off(
    admin_client, mongo_db
):
    pid, count_id, _bc = _counted_short(admin_client, mongo_db, on_hand=5, counted=2)

    r = admin_client.post(
        f"/inventory/stock-count/{count_id}/reconcile",
        json={"overrides": [{"product_id": pid, "accepted_quantity": 4}]},
    )

    assert r.status_code == 400, r.text
    assert (
        mongo_db["stock_units"].count_documents({"product_id": pid, "status": "AVAILABLE"})
        == 5
    )
    assert mongo_db["stock_shrinkage"].count_documents({"count_id": count_id}) == 0
    assert (
        mongo_db["stock_counts"].find_one({"count_id": count_id})["status"]
        == "completed"
    ), "a refused override must not park the count in reconciling"


# ============================================================================
# 9. MOVEMENT THAT CANCELS OUT IS STILL MOVEMENT
# ============================================================================
# "Did this line move while the session was open?" used to be answered by
# comparing two TOTALS. One frame sells at the till at 10:15 and one is
# received into the stockroom at 11:00: the totals are identical, the line
# reads as untouched, the counter's honest shelf count of 2 is banked as
# shrinkage, and the write-off destroys a frame the shop still owns and could
# still sell. The session now records WHICH units were on hand when it opened,
# and a different SET of units is movement whatever the totals say.


def _receive_one_into_the_stockroom(mongo_db, product_id: str) -> str:
    """A GRN landing mid-count: one more unit of the same style, in the back
    room, where the counter walking the shelf will never see it."""
    return _seed_units(mongo_db, product_id, 1)[0]


def _available_unit_ids(mongo_db, product_id: str, store_id: str = STORE) -> set:
    """The SET of units on the shelf right now -- not how many, WHICH."""
    return {
        u["stock_id"]
        for u in mongo_db["stock_units"].find(
            {"product_id": product_id, "store_id": store_id, "status": "AVAILABLE"}
        )
    }


def _start_in_category(client, category: str) -> str:
    r = client.post("/inventory/stock-count/start", json={"category": category})
    assert r.status_code == 200, r.text
    return r.json()["count_id"]


def test_a_sale_and_a_delivery_that_cancel_out_are_not_a_missing_frame(
    admin_client, mongo_db
):
    """3 on the books. One sells at 10:15, one is received at 11:00, and at
    12:00 the counter walks the shelf and honestly writes 2. The books say 3
    both times -- and 2 frames on the shelf plus 1 in the stockroom is still
    3 sellable frames. Nothing is missing."""
    pid = _seed_product(mongo_db, cost=2000.0)
    barcodes = _seed_units(mongo_db, pid, 3)
    count_id = _start(admin_client)

    assert _sell_one_at_the_till(mongo_db, pid) is not None  # 10:15
    _receive_one_into_the_stockroom(mongo_db, pid)  # 11:00

    _type_for(admin_client, mongo_db, count_id, barcodes[2], 2)
    body = admin_client.post(
        f"/inventory/stock-count/{count_id}/complete", json={}
    ).json()
    line = body["variances"][0]

    assert line["system_quantity"] == 3
    assert line["system_quantity_now"] == 3, (
        "the two TOTALS are identical -- that is the whole trap; if this is "
        "not 3 the case being tested has not been set up"
    )
    assert line["units_changed_during_count"] is True, (
        "a different set of frames is on hand than when the session opened"
    )
    assert line["moved_during_count"] is True, (
        "equal-and-opposite movement cancelled out and the line read as "
        "untouched, so an honest shelf count was banked as shrinkage"
    )
    assert body["shrinkage_units"] == 0, (
        f"a real frame was reported missing: {body['shrinkage_units']} unit(s) "
        f"worth Rs {body['shrinkage_value']}"
    )
    assert body["shrinkage_value"] == 0.0
    assert body["lines_moved_during_count"] == 1


def test_the_write_off_spares_the_shelf_when_movement_cancelled_out(
    admin_client, mongo_db
):
    """The end of that same day: an ADMIN presses write-off anyway. Every
    frame the shop still owns must still be there -- the SAME frames, not
    merely the same number of them."""
    pid = _seed_product(mongo_db, cost=2000.0)
    barcodes = _seed_units(mongo_db, pid, 3)
    count_id = _start(admin_client)
    _sell_one_at_the_till(mongo_db, pid)
    _receive_one_into_the_stockroom(mongo_db, pid)
    _type_for(admin_client, mongo_db, count_id, barcodes[2], 2)
    admin_client.post(f"/inventory/stock-count/{count_id}/complete", json={})

    on_the_shelf_before = _available_unit_ids(mongo_db, pid)
    assert len(on_the_shelf_before) == 3

    r = admin_client.post(f"/inventory/stock-count/{count_id}/reconcile", json={})
    assert r.status_code == 200, r.text
    body = r.json()

    assert body["units_voided"] == 0, "there was nothing missing to write off"
    assert body["lines_skipped_moved"] == 1
    assert _available_unit_ids(mongo_db, pid) == on_the_shelf_before, (
        "a good frame was destroyed and can no longer be sold"
    )
    assert mongo_db["stock_shrinkage"].count_documents({"count_id": count_id}) == 0


def test_a_shelf_whose_every_frame_was_replaced_is_not_an_untouched_shelf(
    admin_client, mongo_db
):
    """The purest form of the bug: 3 frames go out on a transfer and 3 fresh
    ones arrive while the session is open. The total never moved and not one
    of the frames is the same, so this count is stale and must be flagged --
    never settled against the opening snapshot."""
    pid = _seed_product(mongo_db, cost=2000.0)
    barcodes = _seed_units(mongo_db, pid, 3)
    count_id = _start(admin_client)

    before = _available_unit_ids(mongo_db, pid)
    mongo_db["stock_units"].update_many(
        {"product_id": pid, "store_id": STORE, "status": "AVAILABLE"},
        {"$set": {"status": "TRANSFERRED"}},
    )
    _seed_units(mongo_db, pid, 3)
    after = _available_unit_ids(mongo_db, pid)
    assert len(after) == 3 and not (before & after), "set up: every frame replaced"

    _type_for(admin_client, mongo_db, count_id, barcodes[0], 3)
    body = admin_client.post(
        f"/inventory/stock-count/{count_id}/complete", json={}
    ).json()
    line = body["variances"][0]

    assert line["system_quantity"] == 3 and line["system_quantity_now"] == 3
    assert line["variance"] == 0
    assert line["units_changed_during_count"] is True
    assert line["moved_during_count"] is True, (
        "every frame on this shelf changed hands during the count; the "
        "matching totals are a coincidence, not a clean line"
    )


def test_a_shelf_nobody_touched_is_still_not_flagged_as_moved(
    admin_client, mongo_db
):
    """The discriminator: flagging on the SET must not flag every line, or a
    genuine shortage would never be correctable again."""
    pid, count_id, _ = _counted_short(admin_client, mongo_db, on_hand=5, counted=3)

    doc = mongo_db["stock_counts"].find_one({"count_id": count_id})
    line = doc["variances"][0]
    assert line["units_changed_during_count"] is False
    assert line["moved_during_count"] is False

    body = admin_client.post(
        f"/inventory/stock-count/{count_id}/reconcile", json={}
    ).json()
    assert body["units_voided"] == 2, "a real shortage is still written off"
    assert body["lines_skipped_moved"] == 0
    assert len(_available_unit_ids(mongo_db, pid)) == 3


def test_the_opening_snapshot_is_a_set_of_units_not_just_a_total(
    admin_client, mongo_db
):
    """The mechanism itself, without reference to its internals: an untouched
    shelf fingerprints the same twice, and swapping one frame for another
    changes the fingerprint while leaving the total alone."""
    category = f"CAT-{uuid.uuid4().hex[:8]}"
    pid = _seed_product(mongo_db, cost=2000.0, category=category)
    _seed_units(mongo_db, pid, 3)

    def _snapshot(count_id):
        return mongo_db["stock_counts"].find_one({"count_id": count_id})

    first = _snapshot(_start_in_category(admin_client, category))
    second = _snapshot(_start_in_category(admin_client, category))
    assert first["system_quantities"] == {pid: 3}
    assert pid in (first.get("system_unit_fingerprints") or {}), (
        "the session recorded how many units were on hand but not WHICH ones, "
        "so movement that cancels out will read as an untouched shelf"
    )
    assert (
        first["system_unit_fingerprints"][pid]
        == second["system_unit_fingerprints"][pid]
    ), "nothing moved between these two sessions, so the picture must match"

    _sell_one_at_the_till(mongo_db, pid)
    _receive_one_into_the_stockroom(mongo_db, pid)
    third = _snapshot(_start_in_category(admin_client, category))

    assert third["system_quantities"][pid] == 3, "the TOTAL is unchanged"
    assert (
        third["system_unit_fingerprints"][pid]
        != first["system_unit_fingerprints"][pid]
    ), "but they are not the same three frames, and the snapshot must say so"


# ============================================================================
# 10. WHICH PRODUCTS A COUNT IS EXPECTED TO WALK
# ============================================================================
# The same snapshot, used by the blind day-end count to know how much of the
# shelf was walked. Tested here because it reads the real stock ledger.


def test_the_scope_snapshot_lists_the_products_with_stock_at_this_store(
    mongo_db,
):
    from api.routers.inventory import _scoped_product_ids

    category = f"CAT-{uuid.uuid4().hex[:8]}"
    kept = _seed_product(mongo_db, category=category)
    _seed_units(mongo_db, kept, 2)
    also_kept = _seed_product(mongo_db, category=category)
    _seed_units(mongo_db, also_kept, 1)
    other_store = _seed_product(mongo_db, category=category)
    _seed_units(mongo_db, other_store, 3, store_id="ST-ELSEWHERE")
    no_stock = _seed_product(mongo_db, category=category)

    scope = _scoped_product_ids(_DBProxy(mongo_db), STORE, category)

    assert set(scope) == {kept, also_kept}, (
        "the scope is the SET of products this store actually has on hand"
    )
    assert other_store not in scope and no_stock not in scope


def test_a_category_with_no_products_expects_nothing_not_everything(mongo_db):
    """The dangerous fallback: an empty category must not silently widen to
    the whole store."""
    from api.routers.inventory import _scoped_product_ids

    pid = _seed_product(mongo_db, category="REAL-CATEGORY")
    _seed_units(mongo_db, pid, 2)

    assert _scoped_product_ids(_DBProxy(mongo_db), STORE, "NO-SUCH-CATEGORY") == []


def test_a_scope_that_cannot_be_read_is_not_an_empty_shelf(mongo_db):
    """"I could not look" must never be recorded as "there was nothing to
    look at" -- an empty scope reads as a completed full count."""
    from api.routers.inventory import _scoped_product_ids

    assert _scoped_product_ids(None, STORE) is None
    assert _scoped_product_ids(_DBProxy(mongo_db), "") is None


# ============================================================================
# 11. ONE DEFINITION OF "ON HAND" INSIDE ONE VERDICT
# ============================================================================
# The count's verdict has two halves and they used to read the shelf two
# different ways:
#   * COVERAGE  (which products the session is expected to walk) listed
#     ["AVAILABLE", "RESERVED"];
#   * VARIANCE  (what the system thinks is on hand per line) used the canonical
#     allowlist, which also tolerates the legacy lowercase "available" /
#     "IN_STOCK" shapes and a unit with no `status` field at all.
# A unit in one of those legacy shapes was therefore INVISIBLE to coverage and
# VISIBLE to the variance: its product never entered the expected SET, so
# skipping it cost the counter nothing and a half-walked shelf locked as a
# clean day-end. The owner ruled (2026-08-25) that the blind count IS the
# day-end, so that is the exact lie this must not permit.
#
# These probe BOTH implementations over the SAME unit and require them to
# agree -- a differential check, so re-splitting the definition fails here
# whichever copy is edited.

# Every shape a physically-present unit is stored in, live or legacy. The CASE
# variants are round-2 finding MF1: `canonical_state` upper-cases before it
# maps, so by this codebase's own rule `reserved` IS a RESERVED unit -- but the
# coverage clause hand-appended the literal "RESERVED" onto an allowlist that
# carried both cases of every other word, so a lowercase `reserved` unit stayed
# out of the expected set and bought a clean day-end over a half-walked shelf.
_ON_HAND_SHAPES = {
    "AVAILABLE": {"status": "AVAILABLE"},
    "RESERVED (held for an order, still on this shelf)": {"status": "RESERVED"},
    "reserved (MF1: legacy lowercase)": {"status": "reserved"},
    "Reserved (title case)": {"status": "Reserved"},
    "IN_STOCK (legacy)": {"status": "IN_STOCK"},
    "in_stock (legacy lowercase)": {"status": "in_stock"},
    "available (legacy lowercase)": {"status": "available"},
    "Available (title case)": {"status": "Available"},
    "padded ' available ' import": {"status": " available "},
    "no status field at all": {},
    "status stored as null": {"status": None},
}

# ...and shapes that are NOT on this shelf, which both halves must also agree
# on -- in their case variants too, or the same split reappears inverted and a
# phantom product is added to every count sheet.
_GONE_SHAPES = {
    "SOLD": {"status": "SOLD"},
    "sold (legacy lowercase)": {"status": "sold"},
    "TRANSFERRED": {"status": "TRANSFERRED"},
    "transferred (legacy lowercase)": {"status": "transferred"},
    "VOID": {"status": "VOID"},
    "QUARANTINED": {"status": "QUARANTINED"},
    "unknown junk status": {"status": "FOO"},
}


def _seed_unit_shaped(mongo_db, product_id: str, shape: Dict[str, Any],
                      store_id: str = STORE):
    """ONE unit stored exactly as `shape` says -- including, deliberately, with
    no `status` key at all."""
    # Same bare-assignment barcode shape the AVAILABLE seeder above uses --
    # already reasoned about in the BUG-104 allow-list, so do not re-inline it.
    bc = f"BC-{uuid.uuid4().hex[:10]}"
    doc: Dict[str, Any] = {
        "stock_id": f"STK-{uuid.uuid4().hex[:8]}",
        "product_id": product_id,
        "store_id": store_id,
        "barcode": bc,
        "quantity": 1,
        "location_code": "DEFAULT",
    }
    doc.update(shape)
    mongo_db["stock_units"].insert_one(doc)


def _both_halves(mongo_db, monkeypatch, store, category, pid):
    """(is this product in the coverage SET, what does the variance expect) --
    read from the two REAL helpers the lock actually calls, not from stubs."""
    from api.routers import blind_stock_take as bst
    from api.routers.inventory import _scoped_product_ids

    monkeypatch.setattr(bst, "_get_db", lambda: _DBProxy(mongo_db))
    scope = _scoped_product_ids(_DBProxy(mongo_db), store, category) or []
    expected = bst._on_hand_resolver(store, [pid])
    return pid in scope, int(expected.get(pid, 0) or 0)


@pytest.mark.parametrize("label", sorted(_ON_HAND_SHAPES))
def test_coverage_and_variance_agree_that_this_unit_is_on_hand(
    mongo_db, monkeypatch, label
):
    store = f"ST-SHAPE-{uuid.uuid4().hex[:6]}"
    category = f"CAT-{uuid.uuid4().hex[:8]}"
    pid = _seed_product(mongo_db, category=category)
    _seed_unit_shaped(mongo_db, pid, _ON_HAND_SHAPES[label], store_id=store)

    in_scope, expected = _both_halves(mongo_db, monkeypatch, store, category, pid)

    assert expected == 1, f"the variance cannot see a unit stored as {label}"
    assert in_scope, (
        f"a unit stored as {label} counts against the variance but never "
        "enters the expected SET, so skipping this product costs the counter "
        "nothing and a partial count locks as a clean day-end"
    )
    assert in_scope == (expected > 0), "the two halves must answer as one"


@pytest.mark.parametrize("label", sorted(_GONE_SHAPES))
def test_coverage_and_variance_agree_that_this_unit_is_gone(
    mongo_db, monkeypatch, label
):
    """The other direction: a unit that has left the shelf must be expected by
    neither half, or every count opens with phantom products to walk."""
    store = f"ST-GONE-{uuid.uuid4().hex[:6]}"
    category = f"CAT-{uuid.uuid4().hex[:8]}"
    pid = _seed_product(mongo_db, category=category)
    _seed_unit_shaped(mongo_db, pid, _GONE_SHAPES[label], store_id=store)

    in_scope, expected = _both_halves(mongo_db, monkeypatch, store, category, pid)

    assert expected == 0, f"a {label} unit is not on hand"
    assert not in_scope, f"a {label} unit must not be expected on the shelf"


@pytest.fixture
def blind_client(mongo_db, monkeypatch):
    """A TestClient over the REAL blind-count router (open / submit / lock),
    with only the DB handle and the store-access check redirected."""
    from api.routers import blind_stock_take as bst

    proxy = _DBProxy(mongo_db)
    monkeypatch.setattr(bst, "_get_db", lambda: proxy)
    monkeypatch.setattr(
        bst, "validate_store_access", lambda sid, u: sid or u.get("active_store_id")
    )

    app = FastAPI()
    app.include_router(bst.router, prefix="/blind")

    async def _user():
        return {
            "user_id": "u-blind",
            "username": "manager",
            "roles": ["ADMIN"],
            "store_ids": [STORE],
            "active_store_id": STORE,
        }

    app.dependency_overrides[get_current_user] = _user
    return TestClient(app)


@pytest.mark.parametrize("label", sorted(_ON_HAND_SHAPES))
def test_a_skipped_product_is_never_free_whatever_shape_its_units_are_in(
    mongo_db, blind_client, label
):
    """End to end over the real /blind/open -> /submit -> /lock routes: two
    products on hand, only one counted. The uncounted one must show up as a
    hole in the day-end no matter which storage shape its unit is in."""
    store = f"ST-BLIND-{uuid.uuid4().hex[:6]}"
    counted = _seed_product(mongo_db)
    _seed_units(mongo_db, counted, 1, store_id=store)
    skipped = _seed_product(mongo_db)
    _seed_unit_shaped(mongo_db, skipped, _ON_HAND_SHAPES[label], store_id=store)

    sid = blind_client.post("/blind/open", json={"store_id": store}).json()["session_id"]
    r = blind_client.post(
        f"/blind/{sid}/submit",
        json={"counts": [{"product_id": counted, "counted_qty": 1}]},
    )
    assert r.status_code == 200, r.text
    locked = blind_client.post(f"/blind/{sid}/lock")
    assert locked.status_code == 200, locked.text
    s = locked.json()["summary"]

    assert s["matched"] == 1, "the one line that WAS walked agrees -- the trap"
    assert s["products_expected"] == 2, (
        f"a unit stored as {label} is on this shelf, so the day-end must "
        "expect the counter to walk it"
    )
    assert skipped in s["products_not_counted"]
    assert s["coverage_percentage"] == 50.0
    assert s["full_count"] is False
    assert s["within_tolerance"] is False, (
        "half the shelf was never looked at; this is not a clean day-end"
    )


def test_a_real_shortage_is_still_short_when_the_whole_shelf_was_walked(
    mongo_db, blind_client
):
    """The discriminator. Coverage must not become the only thing the day-end
    looks at, and a full count must still be allowed to read clean."""
    store = f"ST-BLIND-{uuid.uuid4().hex[:6]}"
    short = _seed_product(mongo_db, cost=2000.0)
    _seed_units(mongo_db, short, 5, store_id=store)
    fine = _seed_product(mongo_db, cost=1000.0)
    _seed_unit_shaped(mongo_db, fine, {"status": "IN_STOCK"}, store_id=store)

    sid = blind_client.post("/blind/open", json={"store_id": store}).json()["session_id"]
    blind_client.post(
        f"/blind/{sid}/submit",
        json={
            "counts": [
                {"product_id": short, "counted_qty": 3},
                {"product_id": fine, "counted_qty": 1},
            ]
        },
    )
    s = blind_client.post(f"/blind/{sid}/lock").json()["summary"]

    assert s["full_count"] is True and s["coverage_percentage"] == 100.0
    assert s["short"] == 1, "two frames are genuinely missing"
    assert s["net_variance_units"] == -2
    assert s["net_variance_value_paise"] == -400000, "2 x Rs 2000, in paise"
    assert s["within_tolerance"] is False


def test_a_unit_held_for_an_order_is_counted_not_reported_as_an_overage(
    mongo_db, blind_client
):
    """A RESERVED unit is committed to somebody's order but it is still
    standing in this shop, so the counter walking the shelf finds it. If the
    coverage half expects it and the variance half does not, an honest count
    of it reads as stock that appeared from nowhere."""
    store = f"ST-BLIND-{uuid.uuid4().hex[:6]}"
    pid = _seed_product(mongo_db, cost=2000.0)
    _seed_unit_shaped(mongo_db, pid, {"status": "RESERVED"}, store_id=store)

    sid = blind_client.post("/blind/open", json={"store_id": store}).json()["session_id"]
    blind_client.post(
        f"/blind/{sid}/submit",
        json={"counts": [{"product_id": pid, "counted_qty": 1}]},
    )
    s = blind_client.post(f"/blind/{sid}/lock").json()["summary"]

    assert s["products_expected"] == 1, "the reserved unit is on this shelf"
    assert s["over"] == 0, (
        "the counter found the reserved frame the books say is here; that is "
        "not an overage"
    )
    assert s["matched"] == 1
    assert s["full_count"] is True and s["within_tolerance"] is True


def test_a_reserved_unit_is_on_the_shelf_to_count_but_not_on_the_shelf_to_sell(
    mongo_db, monkeypatch
):
    """The ONE deliberate difference between the two questions, pinned from
    both sides. A reserved frame is standing in this shop, so the COUNT must
    expect the counter to find it -- and it is committed to somebody else's
    order, so nothing may offer it as sellable stock. Collapsing the two into
    one answer breaks whichever half it is collapsed towards."""
    from api.routers.inventory import _on_hand_by_product

    store = f"ST-RSVD-{uuid.uuid4().hex[:6]}"
    category = f"CAT-{uuid.uuid4().hex[:8]}"
    pid = _seed_product(mongo_db, category=category)
    _seed_unit_shaped(mongo_db, pid, {"status": "RESERVED"}, store_id=store)

    in_scope, count_expects = _both_halves(mongo_db, monkeypatch, store, category, pid)
    assert in_scope and count_expects == 1, "the counter will find this frame"

    sellable = _on_hand_by_product(_DBProxy(mongo_db), [pid], store)
    assert sellable.get(pid, 0) == 0, (
        "a frame held for somebody's order was offered as sellable stock"
    )


# ============================================================================
# 12. ROUND 3: an unreadable scope, an unclassifiable status, a stable print
# ============================================================================


def test_an_unreadable_opening_scope_is_never_a_clean_full_count(
    mongo_db, monkeypatch
):
    """Round-3 coverage twin, cycle side (mirrors the blind count's M4): a
    session whose opening snapshot could NOT be taken must complete as
    coverage UNKNOWN -- never as `coverage 100%, full_count true` (which is
    what an empty {} snapshot reads as)."""
    from database.repositories.product_repository import StockRepository

    client = _client(mongo_db, monkeypatch, ["ADMIN"])
    pid = _seed_product(mongo_db)
    barcodes = _seed_units(mongo_db, pid, 2)

    # The stock collection could not be read when the session opened.
    monkeypatch.setattr(inv_mod, "get_stock_repository", lambda: None)
    count_id = _start(client)
    doc = mongo_db["stock_counts"].find_one({"count_id": count_id})
    assert doc["system_quantities"] is None, (
        '"I could not read the shelf" must never be recorded as "there was '
        'nothing on the shelf" -- {} completes as a clean full count'
    )

    # The shelf is readable again by the time the counter scans and completes.
    monkeypatch.setattr(
        inv_mod,
        "get_stock_repository",
        lambda: StockRepository(mongo_db["stock_units"]),
    )
    r = _type_for(client, mongo_db, count_id, barcodes[0], 2)
    assert r.status_code == 200, r.text
    r = client.post(f"/inventory/stock-count/{count_id}/complete")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["products_expected"] is None
    assert body["coverage_percentage"] is None
    assert body["full_count"] is False, (
        "an unreadable scope certified itself as a fully-walked shelf"
    )


def test_a_category_start_whose_lookup_fails_does_not_snapshot_the_whole_store(
    mongo_db, monkeypatch
):
    """The old fallback: when the category -> product_ids lookup failed, the
    opening snapshot silently widened to the WHOLE STORE -- a category count
    was then judged (and its counter blamed) against shelves it never asked
    to walk. A failed lookup must record an unreadable scope instead."""
    client = _client(mongo_db, monkeypatch, ["ADMIN"])
    pid = _seed_product(mongo_db)
    _seed_units(mongo_db, pid, 3)

    monkeypatch.setattr(
        inv_mod, "_category_product_ids", lambda db, c, **kw: None
    )
    r = client.post("/inventory/stock-count/start", json={"category": "SUNGLASS"})
    assert r.status_code == 200, r.text
    doc = mongo_db["stock_counts"].find_one({"count_id": r.json()["count_id"]})
    assert doc["system_quantities"] is None, (
        "a failed category lookup snapshotted the whole store"
    )


def test_the_category_resolver_reports_failure_as_none_not_as_nothing(mongo_db):
    """`_category_product_ids` is the ONE category resolver both count doors
    share: a failed read is None (unanswerable), an empty category is [] (a
    real answer), and neither may ever mean the other."""
    from api.routers.inventory import _category_product_ids

    class _Exploding:
        def get_collection(self, name):
            class _C:
                def find(self, *a, **k):
                    raise RuntimeError("products collection is down")

            return _C()

    assert _category_product_ids(_Exploding(), "SUNGLASS") is None
    assert _category_product_ids(None, "SUNGLASS") is None
    assert _category_product_ids(_DBProxy(mongo_db), "NO-SUCH-CAT") == []


def test_a_shelf_holding_an_unclassifiable_status_is_never_a_full_count(
    admin_client, mongo_db
):
    """Round-3 residual 4, cycle side: a unit whose status token
    canonicalises to NOTHING (a migration writing "ON HAND") is invisible to
    the expected set AND to every reader -- so twelve such units nobody
    walked used to certify as a clean, fully-covered day-end. While any such
    token exists at the store, the count must refuse to call itself full."""
    pid = _seed_product(mongo_db)
    _seed_units(mongo_db, pid, 2)
    ghost = _seed_product(mongo_db)
    try:
        for _ in range(3):
            # Reuse the shaped seeder (its barcode line is the one the BUG-104
            # guard has already reasoned about -- do not re-inline it).
            _seed_unit_shaped(
                mongo_db, ghost, {"status": "ON HAND"}, store_id=STORE
            )
        count_id = _start(admin_client)
        # Walk EVERY product the session expects, honestly -- so plain
        # coverage is a full 100% and ONLY the tripwire can deny full_count
        # (the module-shared store holds other tests' products too; skipping
        # them would fail coverage anyway and hand this test its answer).
        doc = mongo_db["stock_counts"].find_one({"count_id": count_id})
        for p, q in (doc["system_quantities"] or {}).items():
            r = admin_client.post(
                f"/inventory/stock-count/{count_id}/items",
                json={"product_id": p, "counted_quantity": int(q)},
            )
            assert r.status_code == 200, r.text
        r = admin_client.post(f"/inventory/stock-count/{count_id}/complete")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["products_missed"] == 0, (
            "test precondition: every expected product was walked"
        )
        assert "ON HAND" in body["unknown_status_tokens"]
        assert body["full_count"] is False, (
            "three unclassifiable units nobody walked certified as a clean "
            "full count"
        )
    finally:
        # module-scoped engine: never leak the poison token into later tests
        mongo_db["stock_units"].delete_many({"status": "ON HAND"})


def test_the_blind_day_end_is_never_clean_over_an_unclassifiable_status(
    mongo_db, blind_client
):
    """The same tripwire on the blind path, end to end over the real
    /blind/open -> /submit -> /lock routes."""
    store = f"ST-GHOST-{uuid.uuid4().hex[:6]}"
    pid = _seed_product(mongo_db)
    _seed_units(mongo_db, pid, 2, store_id=store)
    ghost = _seed_product(mongo_db)
    _seed_unit_shaped(mongo_db, ghost, {"status": "ON HAND"}, store_id=store)

    sid = blind_client.post("/blind/open", json={"store_id": store}).json()[
        "session_id"
    ]
    r = blind_client.post(
        f"/blind/{sid}/submit",
        json={"counts": [{"product_id": pid, "counted_qty": 2}]},
    )
    assert r.status_code == 200, r.text
    s = blind_client.post(f"/blind/{sid}/lock").json()["summary"]
    assert s["unknown_status_tokens"] == ["ON HAND"]
    assert s["within_tolerance"] is False, (
        "a store holding units the status vocabulary cannot classify locked "
        "as a clean day-end"
    )
    assert s["full_count"] is False


def test_the_unit_fingerprint_ignores_the_order_mongo_returns_units():
    """The docstring's load-bearing claim ("order-independent") pinned: real
    MongoDB's $addToSet ordering is unspecified (mongomock's happens to be
    stable), so two reads of the SAME shelf must fingerprint identically
    whatever order the units come back in -- otherwise every untouched line
    would flag as moved and no shortage could ever be written off."""
    from api.routers.inventory import _unit_fingerprint

    assert _unit_fingerprint(["u-b", "u-a", "u-c"]) == _unit_fingerprint(
        ["u-c", "u-b", "u-a"]
    )
    assert _unit_fingerprint(["u-a", "u-b"]) != _unit_fingerprint(["u-a", "u-z"])
    assert _unit_fingerprint([]) == _unit_fingerprint(None)


# ============================================================================
# 12. THE RESULT NAMES THE EXACT PIECES -- AND THE WRITE-OFF TAKES THOSE
# ============================================================================
# Owner ruling S1. The write-off used to take the OLDEST available units of a
# short style ("ponytail: oldest-first ... the particular serial voided may
# not be the one that walked"): the frame still on the shelf was destroyed
# and the one that walked stayed on the books, still sellable online.


def test_the_write_off_takes_the_exact_pieces_not_found_not_the_oldest(
    admin_client, mongo_db
):
    pid = _seed_product(mongo_db, cost=1200.0)
    barcodes = _seed_units(mongo_db, pid, 5)  # barcodes[0] is the oldest
    count_id = _start(admin_client)
    for i in (0, 1, 3):  # found the two OLDEST and one more
        _scan(admin_client, count_id, barcodes[i])

    body = _complete(admin_client, count_id)
    line = body["variances"][0]
    assert sorted(m["barcode"] for m in line["missing_units"]) == sorted(
        [barcodes[2], barcodes[4]]
    ), "the result must name the pieces that were not found"
    assert all(m["unit_cost"] == 1200.0 for m in line["missing_units"])
    assert all(m["arrived_at"] for m in line["missing_units"])
    assert body["shrinkage_value"] == 2400.0

    r = admin_client.post(f"/inventory/stock-count/{count_id}/reconcile", json={})
    assert r.status_code == 200, r.text
    status = {u["barcode"]: u["status"] for u in mongo_db["stock_units"].find({"product_id": pid})}
    assert status[barcodes[2]] == status[barcodes[4]] == "VOID"
    assert [status[barcodes[i]] for i in (0, 1, 3)] == ["AVAILABLE"] * 3, (
        "a frame the counter scanned on the shelf was written off"
    )
    row = mongo_db["stock_shrinkage"].find_one({"count_id": count_id})
    assert sorted(row["missing_barcodes"]) == sorted([barcodes[2], barcodes[4]])


def test_a_typed_shortfall_is_counted_but_not_written_off_by_piece(
    admin_client, mongo_db
):
    """3 on the books, the counter types 1 (a piece with no label). Two are
    short -- but WHICH two cannot be known, so none is destroyed."""
    pid = _seed_product(mongo_db, cost=1000.0)
    barcodes = _seed_units(mongo_db, pid, 3)
    count_id = _start(admin_client)
    _type_for(admin_client, mongo_db, count_id, barcodes[0], 1)

    body = _complete(admin_client, count_id)
    line = body["variances"][0]
    assert body["shrinkage_units"] == 2
    assert line["missing_units"] == []
    assert line["missing_unidentified"] == 2

    out = admin_client.post(f"/inventory/stock-count/{count_id}/reconcile", json={}).json()
    assert out["units_voided"] == 0
    assert out["units_not_identified"] == 2
    assert mongo_db["stock_units"].count_documents({"product_id": pid, "status": "AVAILABLE"}) == 3


def test_an_extra_piece_is_reported_and_never_added_to_stock(admin_client, mongo_db):
    """A frame the books put at another shop is on this shelf."""
    pid = _seed_product(mongo_db, cost=900.0)
    barcodes = _seed_units(mongo_db, pid, 2)
    stray = _seed_units(mongo_db, pid, 1, store_id="ST-ELSEWHERE")[0]
    count_id = _start(admin_client)
    for bc in barcodes + [stray]:
        _scan(admin_client, count_id, bc)

    body = _complete(admin_client, count_id)
    line = body["variances"][0]
    assert line["missing_units"] == []
    assert [x["barcode"] for x in line["extra_units"]] == [stray]
    assert line["extra_units"][0]["recorded_store_id"] == "ST-ELSEWHERE"
    assert body["overage_units"] == 1
    assert body["shrinkage_units"] == 0

    admin_client.post(f"/inventory/stock-count/{count_id}/reconcile", json={})
    unit = mongo_db["stock_units"].find_one({"barcode": stray})
    assert unit["store_id"] == "ST-ELSEWHERE" and unit["status"] == "AVAILABLE"


def test_the_result_names_the_styles_nobody_counted(admin_client, mongo_db):
    count_id, pids, barcodes, _cat = _start_in_own_category(
        admin_client, mongo_db, products=3
    )
    _scan(admin_client, count_id, barcodes[pids[0]][0])

    body = _complete(admin_client, count_id)
    assert {n["product_id"] for n in body["not_counted"]} == set(pids[1:])
    assert all(n["product_name"] == "Ray-Ban RB3025" for n in body["not_counted"])
    # a style nobody counted is NOT missing: none of its pieces is listed
    assert {v["product_id"] for v in body["variances"]} == {pids[0]}


def test_a_store_manager_sends_for_write_off_and_destroys_nothing(
    admin_client, manager_client, mongo_db
):
    pid, count_id, barcodes = _counted_short(admin_client, mongo_db, on_hand=4, counted=2)

    r = manager_client.post(
        f"/inventory/stock-count/{count_id}/write-off-request", json={"notes": "checked"}
    )
    assert r.status_code == 200, r.text
    done = mongo_db["stock_counts"].find_one({"count_id": count_id})
    none_found = sum(len(n["missing_units"]) for n in done.get("none_found") or [])
    assert r.json()["pieces"] == 2 + none_found, "the named pieces + the none-found ones"
    assert mongo_db["stock_units"].count_documents({"product_id": pid, "status": "AVAILABLE"}) == 4
    doc = mongo_db["stock_counts"].find_one({"count_id": count_id})
    assert doc["status"] == "completed"
    assert doc["write_off_request"]["requested_by"] == "u-count"

    again = manager_client.post(f"/inventory/stock-count/{count_id}/write-off-request", json={})
    assert again.status_code == 409
    assert manager_client.post(
        f"/inventory/stock-count/{count_id}/reconcile", json={}
    ).status_code == 403, "sending is not writing off"

    out = admin_client.post(f"/inventory/stock-count/{count_id}/reconcile", json={}).json()
    assert out["units_voided"] == 2
    row = mongo_db["stock_shrinkage"].find_one({"count_id": count_id})
    assert row["write_off_requested_by"] == "u-count"


# ============================================================================
# 13. REVIEW ROUND 1 (PR #1260)
# ============================================================================


def _proxy_with(mongo_db, name, coll):
    real_get = _DBProxy(mongo_db).get_collection

    class _Proxy:
        is_connected = True

        def get_collection(self, n):
            return coll if n == name else real_get(n)

        def __getattr__(self, n):
            return real_get(n)

    return _Proxy()


def test_a_zone_count_can_never_write_off(admin_client, manager_client, mongo_db):
    """B1: a zone is a label, not a scope -- the expected set is the whole
    shop, so a 'Wall A' count names every stockroom piece missing."""
    pid = _seed_product(mongo_db)
    barcodes = _seed_units(mongo_db, pid, 4)
    r = admin_client.post("/inventory/stock-count/start", json={"zone": "Wall A"})
    count_id = r.json()["count_id"]
    _scan(admin_client, count_id, barcodes[0])

    body = _complete(admin_client, count_id)
    assert body["write_off_allowed"] is False
    assert body["none_found"] == [], "never offered for a zone count"

    r = admin_client.post(f"/inventory/stock-count/{count_id}/reconcile", json={})
    assert r.status_code == 400 and "zone" in r.json()["detail"].lower()
    r = manager_client.post(f"/inventory/stock-count/{count_id}/write-off-request", json={})
    assert r.status_code == 400
    assert mongo_db["stock_units"].count_documents({"product_id": pid, "status": "AVAILABLE"}) == 4
    assert mongo_db["stock_counts"].find_one({"count_id": count_id})["status"] == "completed"


def test_a_failed_stock_read_leaves_the_count_ready_to_write_off(
    admin_client, mongo_db, monkeypatch
):
    """M1: the on-hand read used to run AFTER the claim, so a 503 parked the
    count in 'reconciling' with nothing taken."""
    pid, count_id, _bc = _counted_short(admin_client, mongo_db, on_hand=4, counted=2)
    monkeypatch.setattr(inv_mod, "_on_hand_units", lambda *a, **k: None)
    r = admin_client.post(f"/inventory/stock-count/{count_id}/reconcile", json={})
    assert r.status_code == 503
    assert mongo_db["stock_counts"].find_one({"count_id": count_id})["status"] == "completed"


def test_finishing_a_stuck_write_off_that_took_nothing_does_not_close_it(
    admin_client, mongo_db
):
    """M1: 'reconciling' with 0 voided and pieces still named missing must
    not close as reconciled. It goes back to 'completed' -- or the admin
    closes it explicitly, with a reason."""
    pid, count_id, _bc = _counted_short(admin_client, mongo_db, on_hand=4, counted=2)
    mongo_db["stock_counts"].update_one({"count_id": count_id}, {"$set": {"status": "reconciling"}})

    body = admin_client.post(f"/inventory/stock-count/{count_id}/reconcile/finish", json={}).json()
    assert body["status"] == "completed"
    assert mongo_db["stock_counts"].find_one({"count_id": count_id})["status"] == "completed"

    mongo_db["stock_counts"].update_one({"count_id": count_id}, {"$set": {"status": "reconciling"}})
    r = admin_client.post(
        f"/inventory/stock-count/{count_id}/reconcile/finish",
        json={"close_without_write_off": True},
    )
    assert r.status_code == 400, "a close without write-off needs a reason"
    r = admin_client.post(
        f"/inventory/stock-count/{count_id}/reconcile/finish",
        json={"close_without_write_off": True, "notes": "found in the back room"},
    )
    assert r.status_code == 200, r.text
    doc = mongo_db["stock_counts"].find_one({"count_id": count_id})
    assert doc["status"] == "reconciled" and doc["closed_without_write_off"] is True
    assert mongo_db["stock_units"].count_documents({"product_id": pid, "status": "AVAILABLE"}) == 4


def test_a_typed_answer_saved_while_finishing_is_never_dropped(
    admin_client, mongo_db, monkeypatch
):
    """M2: Finish guarded only the number of scans, so a typed answer saved
    mid-Finish was silently left out of the result. The save here is the
    REAL typed door's write (`_record_typed`)."""
    from api.routers.inventory.stock_count import _record_typed

    pid = _seed_product(mongo_db)
    other = _seed_product(mongo_db)
    barcodes = _seed_units(mongo_db, pid, 2)
    _seed_units(mongo_db, other, 1)
    count_id = _start(admin_client)
    _scan(admin_client, count_id, barcodes[0])
    r = _finish_with_a_save_in_the_window(
        admin_client, mongo_db, monkeypatch, count_id,
        lambda doc: _record_typed(_DBProxy(mongo_db), doc, product_id=other,
                                  product_name="", sku="", typed_quantity=1,
                                  notes=None, user_id="u-late"),
    )
    assert r.status_code == 409, r.text
    line = next(v for v in _complete(admin_client, count_id)["variances"] if v["product_id"] == other)
    assert line["typed_quantity"] == 1, "the late typed answer is in the result"


class _ClosesUnderTheWrite:
    """stock_counts, except the count is finished right after the door has
    checked it is open -- so the door's own write matches nothing."""

    def __init__(self, coll):
        self._c = coll
        self.fired = False

    def find_one(self, flt, *args, **kwargs):
        doc = self._c.find_one(flt, *args, **kwargs)
        if not self.fired and doc and doc.get("status") == "in_progress":
            self.fired = True
            self._c.update_one({"count_id": doc["count_id"]}, {"$set": {"status": "completed"}})
        return doc

    def __getattr__(self, name):
        return getattr(self._c, name)


@pytest.mark.parametrize("door", ["scan", "typed"])
def test_an_answer_saved_into_a_count_that_just_closed_is_refused_loudly(
    admin_client, mongo_db, monkeypatch, door
):
    """M3: the typed door reported "recorded" over a write that landed
    nowhere; the scan door reported "already scanned" for the same."""
    pid = _seed_product(mongo_db)
    barcodes = _seed_units(mongo_db, pid, 2)
    count_id = _start(admin_client)
    racing = _ClosesUnderTheWrite(mongo_db["stock_counts"])
    monkeypatch.setattr(inv_mod, "_get_db", lambda: _proxy_with(mongo_db, "stock_counts", racing))
    if door == "scan":
        r = _scan(admin_client, count_id, barcodes[0])
    else:
        r = _type_for(admin_client, mongo_db, count_id, barcodes[0], 1)
    assert racing.fired
    assert r.status_code == 409, r.text
    assert "not saved" in r.json()["detail"].lower()


def test_two_counters_typing_different_styles_keep_both_answers(admin_client, mongo_db):
    """M3: the typed door rewrote the whole list from what it had read, so a
    second counter's save wiped the first counter's answer."""
    from api.routers.inventory.stock_count import _record_typed

    count_id = _start(admin_client)
    stale = mongo_db["stock_counts"].find_one({"count_id": count_id})  # counter B's read
    proxy = _DBProxy(mongo_db)
    _record_typed(proxy, stale, product_id="P-A", product_name="A", sku="A",
                  typed_quantity=2, notes=None, user_id="a")
    _record_typed(proxy, stale, product_id="P-B", product_name="B", sku="B",
                  typed_quantity=0, notes=None, user_id="b")
    doc = mongo_db["stock_counts"].find_one({"count_id": count_id})
    assert {(i["product_id"], i["typed_quantity"]) for i in doc["items"]} == {("P-A", 2), ("P-B", 0)}


def test_a_piece_received_during_the_count_is_added_not_a_moved_style(
    admin_client, mongo_db
):
    """M4: a receipt mid-count made the whole style 'moved'. It is now
    reported as added during the count; the rest of the style is judged."""
    pid = _seed_product(mongo_db, cost=1000.0)
    barcodes = _seed_units(mongo_db, pid, 3)
    count_id = _start(admin_client)
    new_piece = _seed_units(mongo_db, pid, 1)[0]  # received mid-count
    _scan(admin_client, count_id, barcodes[0])
    _scan(admin_client, count_id, barcodes[1])

    line = _complete(admin_client, count_id)["variances"][0]
    assert line["moved_during_count"] is False
    assert [a["barcode"] for a in line["added_during_count"]] == [new_piece]
    assert [m["barcode"] for m in line["missing_units"]] == [barcodes[2]], (
        "the new piece is not missing, the unscanned opening piece is"
    )


def test_a_reserved_piece_is_shown_not_checked_and_never_written_off(
    admin_client, mongo_db
):
    """m1: a piece RESERVED for an order may be in the order drawer."""
    pid = _seed_product(mongo_db)
    barcodes = _seed_units(mongo_db, pid, 3)
    mongo_db["stock_units"].update_one({"barcode": barcodes[2]}, {"$set": {"status": "RESERVED"}})
    count_id = _start(admin_client)
    _scan(admin_client, count_id, barcodes[0])

    body = _complete(admin_client, count_id)
    line = body["variances"][0]
    assert [m["barcode"] for m in line["missing_units"]] == [barcodes[1]]
    assert [m["barcode"] for m in line["reserved_not_checked"]] == [barcodes[2]]
    assert body["shrinkage_units"] == 1

    admin_client.post(f"/inventory/stock-count/{count_id}/reconcile", json={})
    assert mongo_db["stock_units"].find_one({"barcode": barcodes[2]})["status"] == "RESERVED"


class _PieceTransferredMidWriteOff:
    """stock_units, except a missing piece moves to another shop (still
    AVAILABLE there) right after the write-off read which pieces are here."""

    def __init__(self, coll, barcode):
        self._c = coll
        self._bc = barcode
        self.fired = False

    def aggregate(self, *args, **kwargs):
        docs = list(self._c.aggregate(*args, **kwargs))
        if not self.fired:
            self.fired = True
            self._c.update_one({"barcode": self._bc}, {"$set": {"store_id": "ST-OTHER"}})
        return docs

    def __getattr__(self, name):
        return getattr(self._c, name)


def test_a_piece_transferred_mid_write_off_is_not_voided_at_the_other_shop(
    admin_client, mongo_db, monkeypatch
):
    """m4: the write must also condition on the shop."""
    pid, count_id, barcodes = _counted_short(admin_client, mongo_db, on_hand=3, counted=2)
    racing = _PieceTransferredMidWriteOff(mongo_db["stock_units"], barcodes[2])
    monkeypatch.setattr(inv_mod, "_get_db", lambda: _proxy_with(mongo_db, "stock_units", racing))
    body = admin_client.post(f"/inventory/stock-count/{count_id}/reconcile", json={}).json()
    assert racing.fired
    unit = mongo_db["stock_units"].find_one({"barcode": barcodes[2]})
    assert unit["status"] == "AVAILABLE" and unit["store_id"] == "ST-OTHER"
    assert body["units_voided"] == 0 and body["units_not_voided"] == 1


def _none_found_count(admin_client, mongo_db, *, products: int, walked: int):
    """A category count over `products` styles (2 pieces each) where only the
    first `walked` styles were scanned; the rest had nothing found."""
    count_id, pids, barcodes, _cat = _start_in_own_category(
        admin_client, mongo_db, products=products, units=2
    )
    for pid in pids[:walked]:
        for bc in barcodes[pid]:
            _scan(admin_client, count_id, bc)
    body = _complete(admin_client, count_id)
    return count_id, pids, barcodes, body


def test_styles_with_nothing_found_are_listed_and_written_off_only_when_confirmed(
    admin_client, mongo_db
):
    """M6 (owner ruling): in a whole-shop / whole-category count a style
    nobody scanned or typed is 'None found'; the admin writes off its exact
    pieces only with a second, explicit confirmation. 9 of 10 styles walked
    is exactly the 90% floor (round 2)."""
    count_id, pids, barcodes, body = _none_found_count(admin_client, mongo_db, products=10, walked=9)
    nf = {n["product_id"]: n for n in body["none_found"]}
    assert set(nf) == {pids[9]}
    assert sorted(m["barcode"] for m in nf[pids[9]]["missing_units"]) == sorted(barcodes[pids[9]])

    out = admin_client.post(f"/inventory/stock-count/{count_id}/reconcile", json={}).json()
    assert out["units_voided"] == 0, "not without the explicit confirmation"
    assert mongo_db["stock_units"].count_documents({"product_id": pids[9], "status": "AVAILABLE"}) == 2

    count_id, pids, barcodes, body = _none_found_count(admin_client, mongo_db, products=10, walked=9)
    assert body["coverage_percentage"] == 90.0
    r = admin_client.post(
        f"/inventory/stock-count/{count_id}/reconcile", json={"include_none_found": True}
    )
    assert r.status_code == 200, r.text
    assert r.json()["units_voided"] == 2
    assert mongo_db["stock_units"].count_documents({"product_id": pids[9], "status": "VOID"}) == 2
    row = mongo_db["stock_shrinkage"].find_one({"count_id": count_id})
    assert row["none_found"] is True


def test_none_found_is_refused_below_the_coverage_floor(admin_client, mongo_db, monkeypatch):
    """Round 2: on a half-walked count every unwalked style reads as 'None
    found'. Below the SUPERADMIN-tunable floor (default 90%) the server
    refuses -- and the count stays ready for the ordinary write-off."""
    count_id, pids, _bc, body = _none_found_count(admin_client, mongo_db, products=10, walked=8)
    assert body["coverage_percentage"] == 80.0
    r = admin_client.post(
        f"/inventory/stock-count/{count_id}/reconcile", json={"include_none_found": True}
    )
    assert r.status_code == 400, r.text
    assert "8 of 10 styles" in r.json()["detail"]
    assert mongo_db["stock_counts"].find_one({"count_id": count_id})["status"] == "completed"
    assert mongo_db["stock_units"].count_documents(
        {"product_id": {"$in": pids[8:]}, "status": "AVAILABLE"}) == 4

    # The floor is a SUPERADMIN setting: lowered to 75%, 80% passes.
    from api.services import policy_engine

    real = policy_engine.get_policy
    monkeypatch.setattr(
        policy_engine, "get_policy",
        lambda key, scope=None, **kw: 75.0
        if key == "inventory.count_none_found_min_coverage_pct" else real(key, scope, **kw),
    )
    r = admin_client.post(
        f"/inventory/stock-count/{count_id}/reconcile", json={"include_none_found": True}
    )
    assert r.status_code == 200, r.text
    assert r.json()["units_voided"] == 4


def test_the_none_found_floor_is_a_superadmin_policy_defaulting_to_90():
    from api.services.policy_registry import REGISTRY

    spec = REGISTRY["inventory.count_none_found_min_coverage_pct"]
    assert spec.default == 90.0
    assert tuple(spec.write_roles) == ("SUPERADMIN",)


def test_a_new_style_received_and_scanned_during_the_count_is_added_not_count_again(
    admin_client, mongo_db
):
    """Round 2 minor: a style with NO stock when a whole-shop count opened,
    received and scanned during it, used to read 'count again'."""
    count_id = _start(admin_client)
    pid = _seed_product(mongo_db)
    fresh = _seed_units(mongo_db, pid, 1)[0]  # received mid-count
    _scan(admin_client, count_id, fresh)

    body = _complete(admin_client, count_id)
    line = next(v for v in body["variances"] if v["product_id"] == pid)
    assert line["moved_during_count"] is False
    assert [a["barcode"] for a in line["added_during_count"]] == [fresh]
    assert line["overage_units"] == 0 and line["shortage_units"] == 0


def test_a_category_counts_scope_comes_from_the_one_category_resolver(admin_client, mongo_db):
    """Round 3 (F3): the 'in scope, empty at open' check re-typed the
    category query and dropped is_active, so an INACTIVE style -- outside
    every count's scope by _category_product_ids -- was taken as in scope.
    One resolver: the inactive style is not 'added during the count'."""
    count_id, _pids, _bc, category = _start_in_own_category(admin_client, mongo_db, products=1)
    retired = _seed_product(mongo_db, category=category, is_active=False)
    piece = _seed_units(mongo_db, retired, 1)[0]
    live = _seed_product(mongo_db, category=category)
    fresh = _seed_units(mongo_db, live, 1)[0]
    _scan(admin_client, count_id, piece)
    _scan(admin_client, count_id, fresh)

    lines = {v["product_id"]: v for v in _complete(admin_client, count_id)["variances"]}
    assert [a["barcode"] for a in lines[live]["added_during_count"]] == [fresh]
    assert lines[retired]["added_during_count"] == [], "an inactive style is not in scope"
