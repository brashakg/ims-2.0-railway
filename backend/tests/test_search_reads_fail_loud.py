"""R16 / Codex PR-1435 round 2 (R2-A): a failed customer or order read must
answer 503 (the global search and the lists then show "Could not search ...
Retry"), never a 200 with an empty list that reads "No customer matches" /
"No order matches". Drives the REAL repositories over a collection whose reads
fail like a dropped Mongo connection; a healthy collection is the control."""

import asyncio
from datetime import datetime, timezone
import os

os.environ.setdefault("JWT_SECRET_KEY", "test-key-search-fail-loud")

import pytest  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from pymongo.errors import AutoReconnect  # noqa: E402

from strict_fakes import StrictDB  # noqa: E402
from database.repositories.customer_repository import CustomerRepository  # noqa: E402
from database.repositories.order_repository import OrderRepository  # noqa: E402
from api.routers import customers as cust_mod  # noqa: E402
from api.routers.orders import lists as order_lists  # noqa: E402

MANAGER = {"user_id": "u-m", "roles": ["STORE_MANAGER"], "store_ids": ["S1"], "active_store_id": "S1"}
ADMIN = {"user_id": "u-a", "roles": ["ADMIN"], "store_ids": ["S1"], "active_store_id": "S1"}


def _db():
    db = StrictDB()
    db.seed("customers", [{"customer_id": "C1", "name": "Audit Kumar", "mobile": "9810000001", "home_store_id": "S1"}])
    db.seed("orders", [{"order_id": "O1", "order_number": "BV-1", "store_id": "S1", "customer_id": "C1",
                        "customer_name": "Audit Kumar", "status": "CONFIRMED",
                        "created_at": datetime.now(timezone.utc).replace(tzinfo=None)}])
    return db


def _break(coll):
    def boom(*a, **k):
        raise AutoReconnect("injected read failure")

    for name in ("find", "find_one", "count_documents"):
        setattr(coll, name, boom)


@pytest.fixture
def wired(monkeypatch):
    db = _db()
    crepo, orepo = CustomerRepository(db["customers"]), OrderRepository(db["orders"])
    monkeypatch.setattr(cust_mod, "get_customer_repository", lambda: crepo)
    monkeypatch.setattr(order_lists, "get_order_repository", lambda: orepo)
    monkeypatch.setattr(order_lists, "_stamp_status_actor_names", lambda rows: None)
    return db


def _customer_calls(user):
    return [
        lambda: cust_mod.list_customers(search="audit", customer_type=None, exclude_marketing=False,
                                        channel=None, store_id=None, skip=0, limit=8, current_user=user),
        lambda: cust_mod.list_customers(search=None, customer_type=None, exclude_marketing=False,
                                        channel=None, store_id=None, skip=0, limit=8, current_user=user),
        lambda: cust_mod.search_customers(q="audit", current_user=user),
        lambda: cust_mod.search_customer_by_phone(phone="98100", current_user=user),
    ]


def _order_calls(user):
    return [
        lambda: order_lists.list_orders(store_id=None, status=None, customer_id=None, from_date=None,
                                        to_date=None, skip=0, limit=50, current_user=user),
        lambda: order_lists.list_orders(store_id=None, status=None, customer_id="C1", from_date=None,
                                        to_date=None, skip=0, limit=50, current_user=user),
    ]


@pytest.mark.parametrize("user", [MANAGER, ADMIN], ids=["store-manager", "admin"])
def test_healthy_reads_find_the_rows(wired, user):
    for call in _customer_calls(user)[:3]:
        out = asyncio.run(call())
        assert len(out["customers"]) == 1
    assert asyncio.run(_customer_calls(user)[3]())["customers"]
    for call in _order_calls(user):
        assert len(asyncio.run(call())["orders"]) == 1


@pytest.mark.parametrize("user", [MANAGER, ADMIN], ids=["store-manager", "admin"])
def test_failed_customer_reads_answer_503_never_no_matches(wired, user):
    _break(wired["customers"])
    for call in _customer_calls(user):
        with pytest.raises(HTTPException) as e:
            asyncio.run(call())
        assert e.value.status_code == 503


@pytest.mark.parametrize("user", [MANAGER, ADMIN], ids=["store-manager", "admin"])
def test_failed_order_reads_answer_503_never_no_matches(wired, user):
    _break(wired["orders"])
    for call in _order_calls(user):
        with pytest.raises(HTTPException) as e:
            asyncio.run(call())
        assert e.value.status_code == 503


# --- products: the palette's third section (GET /products?search=) ----------
# Before: a failed read answered 200 with no products AND that empty page was
# cached, so the search still said "no products" after the database was back
# (native probe, ims_claude_r6_1435_20261112_r2).


def _product_client(monkeypatch, broken):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from api.routers import products as prod_mod
    from api.routers.auth import get_current_user
    from api.services.cache import cache
    from database.repositories.product_repository import ProductRepository

    db = StrictDB()
    db.seed("products", [{"product_id": "P1", "sku": "AUDITSKU1", "brand": "Audit", "model": "AuditFrame",
                          "name": "Audit Frame", "category": "FRAME", "is_active": True}])
    if broken:
        _break(db["products"])
    monkeypatch.setattr(prod_mod, "get_product_repository", lambda: ProductRepository(db["products"]))
    app = FastAPI()
    app.include_router(prod_mod.router, prefix="/products")
    app.dependency_overrides[get_current_user] = lambda: MANAGER
    return TestClient(app), cache


def test_failed_product_search_answers_503_and_caches_nothing(monkeypatch):
    client, cache = _product_client(monkeypatch, broken=True)
    res = client.get("/products", params={"search": "audit", "limit": 11})
    assert res.status_code == 503
    # Recovery: the next search reads the database, not a cached empty page.
    client, _ = _product_client(monkeypatch, broken=False)
    ok = client.get("/products", params={"search": "audit", "limit": 11})
    assert ok.status_code == 200 and ok.json()["products"], ok.json()


# --- products: the counter's category chips, brand filter and plain list ----
# Before (Codex verifier, PR-1435): the brand / category / unfiltered branches
# read fail-soft, answered 200 with no products and cached that empty page, so
# the POS General Counter said "Nothing in stock matches that." with no Retry
# during the outage AND after the database was back.
@pytest.mark.parametrize(
    "params",
    [{"category": "FR"}, {"brand": "Audit"}, {}],
    ids=["category", "brand", "unfiltered"],
)
def test_failed_product_list_reads_answer_503_and_cache_nothing(monkeypatch, params):
    params = {**params, "limit": 13}
    client, _ = _product_client(monkeypatch, broken=True)
    res = client.get("/products", params=params)
    assert res.status_code == 503, res.json()
    client, _ = _product_client(monkeypatch, broken=False)
    ok = client.get("/products", params=params)
    assert ok.status_code == 200 and ok.json()["products"], ok.json()


# --- database not connected at all (verifier, PR-1435 round 3) --------------
# Before: in production with Mongo disconnected, get_*_repository() returns
# None and these routes answered 200 with empty lists while login still worked
# from the token -- the palette said "No customer / order / product matches"
# and the till said "No customers found". Not connected is a failed read: 503.
@pytest.fixture
def no_db(monkeypatch):
    from api.routers import products as prod_mod

    monkeypatch.setattr(cust_mod, "get_customer_repository", lambda: None)
    monkeypatch.setattr(order_lists, "get_order_repository", lambda: None)
    monkeypatch.setattr(prod_mod, "get_product_repository", lambda: None)


@pytest.mark.parametrize("user", [MANAGER, ADMIN], ids=["store-manager", "admin"])
def test_disconnected_customer_and_order_reads_answer_503(no_db, user):
    for call in _customer_calls(user) + _order_calls(user):
        with pytest.raises(HTTPException) as e:
            asyncio.run(call())
        assert e.value.status_code == 503


@pytest.mark.parametrize("params", [{"search": "audiq"}, {}], ids=["search", "plain"])
def test_disconnected_product_reads_answer_503(no_db, params):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from api.routers import products as prod_mod
    from api.routers.auth import get_current_user

    app = FastAPI()
    app.include_router(prod_mod.router, prefix="/products")
    app.dependency_overrides[get_current_user] = lambda: MANAGER
    res = TestClient(app).get("/products", params={**params, "limit": 17})
    assert res.status_code == 503, res.json()
