"""F-1427-D: an order list's to_date bound is EXCLUSIVE at the next IST midnight.

created_at is a naive-UTC instant (RUN-02); a day D in the shop is
[ist_day_start_utc(D), ist_day_start_utc(D + 1)). The old bound was `$lte` the
next IST midnight, so an order stamped exactly 00:00:00.000 IST on D + 1 was
listed (and summed) as day D. Every repository read that windows by
from_date/to_date shares the rule; each one is checked here.

Runs on mongomock by default; set IMS_DATE_BOUND_MONGO=host:port/db to run the
same checks against a real mongod (the database name must start ims_claude_).
"""
from __future__ import annotations

import os
from datetime import date, timedelta

import mongomock
import pytest
from pymongo import MongoClient

from api.utils.ist import ist_day_start_utc
from database.repositories.order_repository import OrderRepository

D = date(2026, 11, 30)
NEXT_MIDNIGHT = ist_day_start_utc(D + timedelta(days=1))  # 2026-11-30 18:30 UTC
LAST_MS = NEXT_MIDNIGHT - timedelta(milliseconds=1)  # 23:59:59.999 IST on D


@pytest.fixture
def coll():
    target = os.environ.get("IMS_DATE_BOUND_MONGO")
    if not target:
        yield mongomock.MongoClient().db.orders
        return
    hostport, dbname = target.split("/", 1)
    assert dbname.startswith("ims_claude_"), dbname
    host, port = hostport.split(":")
    assert host in ("127.0.0.1", "localhost"), host
    client = MongoClient(host, int(port), serverSelectionTimeoutMS=3000)
    c = client[dbname]["orders_f1427d_probe"]
    assert c.database.name == dbname
    c.drop()
    yield c
    c.drop()
    client.close()


def _seed(coll):
    for oid, at in (("LAST", LAST_MS), ("MIDNIGHT", NEXT_MIDNIGHT)):
        coll.insert_one({
            "order_id": oid, "store_id": "S1", "salesperson_id": "u1",
            "status": "CONFIRMED", "grand_total": 100.0, "items": [], "created_at": at,
        })


def test_store_list_puts_the_midnight_order_on_the_next_day(coll):
    _seed(coll)
    repo = OrderRepository(coll)
    day = {o["order_id"] for o in repo.find_by_store("S1", from_date=D, to_date=D)}
    nxt = {o["order_id"] for o in repo.find_by_store(
        "S1", from_date=D + timedelta(days=1), to_date=D + timedelta(days=1))}
    assert day == {"LAST"}
    assert nxt == {"MIDNIGHT"}


def test_salesperson_list_uses_the_same_exclusive_bound(coll):
    _seed(coll)
    repo = OrderRepository(coll)
    got = {o["order_id"] for o in repo.find_by_salesperson("u1", from_date=D, to_date=D)}
    assert got == {"LAST"}


def test_summary_and_performance_do_not_count_the_next_day(coll):
    _seed(coll)
    repo = OrderRepository(coll)
    summary = repo.get_sales_summary("S1", D, D)
    assert summary.get("order_count", summary.get("total_orders")) == 1, summary
    perf = repo.get_salesperson_performance("S1", D, D)
    assert [p["order_count"] for p in perf] == [1], perf
