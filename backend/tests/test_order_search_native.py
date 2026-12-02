"""
IMS 2.0 - GET /orders/search on NATIVE Mongo: a surname, a full name and
today's order are found (PR #1448 review, F-1427-K).
==========================================================================
The Ctrl+K palette asks GET /orders/search. The reviewer (real browser, real
HTTP, native Mongo) found three misses, all in the one shared matcher
OrderRepository.search_orders (the delivery-counter ?q= reads it too):

* every typed word had to START order_number / customer_name / phone, so a
  surname ("SHARMA") or a full name ("RAHUL NEWEST") found nothing;
* it read 100 rows in storage order (oldest first) and only THEN dropped rows
  older than the 30-day horizon, so a first name shared by 100+ older orders
  hid today's order from a cashier, and an admin's rows were the oldest.

Real routes, real JWT, real pymongo (no database doubles). Runs where
test_d95_one_record_native runs (CI's mongo service; on a PC MONGO_HOST /
MONGO_PORT / MONGO_DATABASE of a loopback Mongo). No emoji (cp1252).
"""

from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("JWT_SECRET_KEY", "test-secret-key-for-unit-tests")
os.environ.setdefault("MONGODB_URI", "")

from tests.test_d95_one_record_native import _open_native  # noqa: E402
from tests.test_delivery_counter_horizon_search import STORE, _headers  # noqa: E402

NOW = datetime.now()


def _order(oid, name, created_at, status="READY", number=None):
    return {"order_id": oid, "order_number": number or ("ORD-" + oid), "store_id": STORE,
            "customer_id": "c-" + oid, "customer_name": name, "customer_phone": "9000000000",
            "status": status, "items": [], "grand_total": 100.0, "amount_paid": 100.0,
            "balance_due": 0.0, "payment_status": "PAID", "created_at": created_at}


@pytest.fixture()
def native(monkeypatch):
    from api.routers import orders as orders_module
    from database.repositories.customer_repository import CustomerRepository
    from database.repositories.order_repository import OrderRepository

    client, name = _open_native()
    db = client[name]
    assert db.name == name and name not in client.list_database_names(), name
    # 120 old "RAHUL OLD n" orders inserted FIRST (storage order = oldest first),
    # then today's RAHUL and a surname-only target.
    db["orders"].insert_many(
        [_order(f"old-{i:03d}", f"RAHUL OLD {i}", NOW - timedelta(days=60)) for i in range(120)]
    )
    db["orders"].insert_many([
        _order("rah-new", "RAHUL NEWEST", NOW - timedelta(hours=2)),
        _order("priya", "PRIYA SHARMA", NOW - timedelta(hours=3)),
        _order("nodate", "RAHUL UNDATED", "2026-11-30"),  # a string date is kept, never lost
    ])
    monkeypatch.setattr(orders_module, "get_order_repository", lambda: OrderRepository(db["orders"]))
    monkeypatch.setattr(orders_module, "get_customer_repository", lambda: CustomerRepository(db["customers"]))
    yield db
    client.drop_database(name)
    client.close()


def _search(client, roles, q, path="/api/v1/orders/search"):
    r = client.get(path, headers=_headers(roles), params={"q": q})
    assert r.status_code == 200, r.text
    return [o["id"] for o in r.json()["orders"]]


def test_a_surname_and_a_full_name_find_the_order(client, native):
    assert "priya" in _search(client, ["SALES_STAFF"], "SHARMA")
    assert "priya" in _search(client, ["SALES_STAFF"], "priya sharma")
    assert _search(client, ["SALES_STAFF"], "RAHUL NEWEST") == ["rah-new"]
    # a word still starts a word: "HARMA" is inside SHARMA, not a word start
    assert "priya" not in _search(client, ["SALES_STAFF"], "HARMA")


def test_a_cashier_finds_todays_order_behind_100_older_namesakes(client, native):
    ids = _search(client, ["SALES_STAFF"], "RAHUL")
    assert "rah-new" in ids and "nodate" in ids
    assert not any(i.startswith("old-") for i in ids)  # the 30-day horizon still holds


def test_an_admin_sees_the_newest_match_first(client, native):
    ids = _search(client, ["SUPERADMIN"], "RAHUL")
    assert ids[0] == "rah-new", ids[:3]
    assert len(ids) == 100  # still one bounded page


def test_the_delivery_counter_search_finds_todays_ready_order(client, native):
    ids = _search(client, ["SALES_STAFF"], "RAHUL", path="/api/v1/orders/pending/delivery")
    assert "rah-new" in ids
    assert "priya" in _search(client, ["SALES_STAFF"], "SHARMA", path="/api/v1/orders/pending/delivery")


# --- A failed read is never a false "no match" / "not found" (PR #1448 review) ---
# pymongo itself raises (AutoReconnect) for the "orders" collection only: the
# customer read behind the named-lookup exemption still works.


@pytest.fixture()
def orders_down(native, monkeypatch):
    _fail_collection(monkeypatch, "orders")
    return native


def _fail_collection(monkeypatch, collection):
    """pymongo itself raises (AutoReconnect) on find / find_one of ONE
    collection; every other collection keeps answering."""
    from pymongo.collection import Collection
    from pymongo.errors import AutoReconnect

    real_find, real_find_one = Collection.find, Collection.find_one

    def _guard(real):
        def call(self, *a, **kw):
            if self.name == collection:
                raise AutoReconnect(f"simulated: {collection} unreachable")
            return real(self, *a, **kw)
        return call

    monkeypatch.setattr(Collection, "find", _guard(real_find))
    monkeypatch.setattr(Collection, "find_one", _guard(real_find_one))


@pytest.mark.parametrize("path", ["/api/v1/orders/search", "/api/v1/orders/pending/delivery"])
def test_a_failed_search_answers_503_not_an_empty_list(client, orders_down, path):
    r = client.get(path, headers=_headers(["SALES_STAFF"]), params={"q": "RAHUL NEWEST"})
    assert r.status_code == 503, (r.status_code, r.text)


def test_a_failed_queue_read_answers_503_not_an_empty_queue(client, orders_down):
    r = client.get("/api/v1/orders/pending/delivery", headers=_headers(["SALES_STAFF"]))
    assert r.status_code == 503, (r.status_code, r.text)


def test_a_failed_single_read_answers_503_not_404(client, native, monkeypatch):
    ok = client.get("/api/v1/orders/rah-new", headers=_headers(["SUPERADMIN"]))
    assert ok.status_code == 200, ok.text
    gone = client.get("/api/v1/orders/no-such-order", headers=_headers(["SUPERADMIN"]))
    assert gone.status_code == 404, gone.text  # a truly absent order is still 404
    from pymongo.collection import Collection
    from pymongo.errors import AutoReconnect

    real = Collection.find_one

    def find_one(self, *a, **kw):
        if self.name == "orders":
            raise AutoReconnect("simulated: orders unreachable")
        return real(self, *a, **kw)

    monkeypatch.setattr(Collection, "find_one", find_one)
    r = client.get("/api/v1/orders/rah-new", headers=_headers(["SUPERADMIN"]))
    assert r.status_code == 503, (r.status_code, r.text)


# --- D152: the named-customer exemption lifts the window for THAT customer's
# own orders only (PR #1448 review, lead decision D152) ---
# "kumar" resolves to ONE customer (Kumar Opticals; the customer matcher reads
# a name from its start, so "Ravi Kumar" is not a hit). The order matcher reads
# any word, so it also finds Ravi Kumar's orders -- and before D152 the
# exemption then handed a cashier Ravi Kumar's 45-day-old order too.

BOTH = ["/api/v1/orders/search", "/api/v1/orders/pending/delivery"]


@pytest.fixture()
def kumar(native):
    old, new = NOW - timedelta(days=45), NOW - timedelta(hours=1)
    native["customers"].insert_many([
        {"customer_id": "c-ko", "name": "Kumar Opticals", "mobile": "9111100001", "home_store_id": STORE},
        {"customer_id": "c-ravi", "name": "Ravi Kumar", "mobile": "9111100002", "home_store_id": STORE},
    ])
    ko = {"customer_id": "c-ko", "customer_phone": "9111100001"}
    ravi = {"customer_id": "c-ravi", "customer_phone": "9111100002"}
    native["orders"].insert_many([
        {**_order("ko-old", "Kumar Opticals", old), **ko},
        {**_order("ko-new", "Kumar Opticals", new), **ko},
        {**_order("ravi-old", "Ravi Kumar", old), **ravi},
        {**_order("ravi-new", "Ravi Kumar", new), **ravi},
    ])
    return native


@pytest.mark.parametrize("path", BOTH)
def test_the_exemption_lifts_the_window_for_the_named_customer_only(client, kumar, path):
    ids = set(_search(client, ["SALES_STAFF"], "kumar", path=path))
    assert {"ko-old", "ko-new", "ravi-new"} <= ids, ids  # own history + recent others
    assert "ravi-old" not in ids, ids  # another customer's old order stays clamped
    # the phone of the customer still opens her whole history (exemption intact)
    assert {"ko-old", "ko-new"} <= set(_search(client, ["SALES_STAFF"], "9111100001", path=path))


@pytest.mark.parametrize("path", BOTH)
def test_an_admin_still_sees_every_match(client, kumar, path):
    ids = set(_search(client, ["SUPERADMIN"], "kumar", path=path))
    assert {"ko-old", "ko-new", "ravi-old", "ravi-new"} <= ids, ids


@pytest.mark.parametrize("path", BOTH)
def test_a_failed_customer_read_answers_503_not_a_clamped_list(client, kumar, monkeypatch, path):
    _fail_collection(monkeypatch, "customers")
    r = client.get(path, headers=_headers(["SALES_STAFF"]), params={"q": "9111100001"})
    assert r.status_code == 503, (r.status_code, r.text)
    # an admin's search never needed the customer read: it still answers
    assert "ko-old" in _search(client, ["SUPERADMIN"], "9111100001", path=path)


@pytest.mark.parametrize("path", BOTH)
def test_a_missing_customer_repository_answers_503(client, kumar, monkeypatch, path):
    from api.routers import orders as orders_module

    monkeypatch.setattr(orders_module, "get_customer_repository", lambda: None)
    r = client.get(path, headers=_headers(["SALES_STAFF"]), params={"q": "9111100001"})
    assert r.status_code == 503, (r.status_code, r.text)
