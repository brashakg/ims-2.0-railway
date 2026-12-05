"""
DEC05-WORKSHOP-02: ONE customer handover across the workshop JOB and its ORDER
===============================================================================
Codex re-audit 2026-12-05: a paid optical order whose job passed QC (READY)
never reached the Delivery Counter (the order stayed CONFIRMED), and a manager's
workshop "Mark Delivered" left the order CONFIRMED with no delivery stamp.

The contract these tests pin (real handlers, real OrderRepository and
WorkshopRepository over strict in-memory collections, stored documents read
back):

  * a job landing READY (QC pass) puts its order READY -> the counter queue;
  * a sibling job still in the lab keeps the order CONFIRMED;
  * the Cashier's counter handover (deliver-with-payment, the second 1500)
    delivers the order AND its READY job once; an exact retry (lost response)
    adds no tender and no second handover;
  * a workshop "Mark Delivered" delivers the order through the same handover;
    a retry on either door changes nothing.

No emoji / non-ASCII (Windows cp1252).
"""

from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("JWT_SECRET_KEY", "test-secret-key-for-unit-tests")
os.environ.setdefault("MONGODB_URI", "")

STORE = "BV-TEST-01"
CASHIER = "u-cashier"
MANAGER = "u-manager"
BENCH = "u-bench"


def _headers(user_id, roles):
    from api.routers.auth import create_access_token

    token = create_access_token(
        {
            "user_id": user_id,
            "username": user_id,
            "roles": list(roles),
            "store_ids": [STORE],
            "active_store_id": STORE,
        }
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def env(monkeypatch):
    from api.routers import orders as om
    from api.routers import workshop as wm
    from api.routers import payout as payout_module
    from database.repositories.order_repository import OrderRepository
    from database.repositories.workshop_repository import WorkshopJobRepository
    from strict_fakes import StrictDB

    db = StrictDB()
    orepo = OrderRepository(db.get_collection("orders"))
    wrepo = WorkshopJobRepository(db.get_collection("workshop_jobs"))
    monkeypatch.setattr(om, "get_order_repository", lambda: orepo)
    monkeypatch.setattr(om, "get_stock_repository", lambda: None)
    monkeypatch.setattr(om, "get_customer_repository", lambda: None)
    monkeypatch.setattr(om, "get_product_repository", lambda: None)
    monkeypatch.setattr(wm, "get_workshop_repository", lambda: wrepo)
    monkeypatch.setattr(wm, "get_order_repository", lambda: orepo)
    monkeypatch.setattr(payout_module, "get_db", lambda: db)
    monkeypatch.setattr(payout_module, "get_user_repository", lambda: None)
    return {"db": db, "orders": orepo, "jobs": wrepo}


def _seed(env, *, paid=1500.0, jobs=(("J-1", "COMPLETED"),)):
    env["orders"].create(
        {
            "order_id": "O-1",
            "order_number": "ORD-T-1",
            "store_id": STORE,
            "customer_id": "c-1",
            "customer_name": "Synthetic Customer",
            "status": "CONFIRMED",
            "order_type": "prescription_order",
            "items": [
                {"item_type": "FRAME", "product_id": "p-f", "quantity": 1, "unit_price": 1000.0, "item_total": 1000.0},
                {"item_type": "LENS", "product_id": "p-l", "quantity": 2, "unit_price": 1000.0, "item_total": 2000.0},
            ],
            "grand_total": 3000.0,
            "amount_paid": paid,
            "balance_due": 3000.0 - paid,
            "payment_status": "PAID" if paid >= 3000 else "PARTIAL",
            "payments": [{"payment_id": "pay-adv", "method": "CASH", "amount": 1500.0}]
            + ([{"payment_id": "pay-bal", "method": "CASH", "amount": 1500.0}] if paid >= 3000 else []),
            "workshop_job_id": jobs[0][0],
        }
    )
    for job_id, status in jobs:
        env["jobs"].create(
            {
                "job_id": job_id,
                "job_number": "WS-" + job_id,
                "order_id": "O-1",
                "store_id": STORE,
                "status": status,
                "fitting_details": {"confirmed_by_sales": True},
                "qc_passed": status == "READY",
            }
        )


def _order(env):
    return env["orders"].find_by_id("O-1")


def _job(env, job_id="J-1"):
    return env["jobs"].find_by_id(job_id)


def test_qc_pass_puts_the_order_on_the_counter_queue(client, env):
    _seed(env)
    r = client.post("/api/v1/workshop/jobs/J-1/qc?passed=true", headers=_headers(BENCH, ["WORKSHOP_STAFF"]))
    assert r.status_code == 200, r.text
    assert _job(env)["status"] == "READY"
    # The counter's queue is DELIVERABLE_STATUSES (READY/SHIPPED): the order
    # must be READY there, not stranded CONFIRMED.
    assert _order(env)["status"] == "READY"
    assert _order(env)["amount_paid"] == 1500.0  # nothing about money moved


def test_a_sibling_job_still_in_the_lab_keeps_the_order_confirmed(client, env):
    _seed(env, jobs=(("J-1", "COMPLETED"), ("J-2", "IN_PROGRESS")))
    r = client.post("/api/v1/workshop/jobs/J-1/qc?passed=true", headers=_headers(BENCH, ["WORKSHOP_STAFF"]))
    assert r.status_code == 200, r.text
    assert _job(env)["status"] == "READY"
    assert _order(env)["status"] == "CONFIRMED"


def test_cashier_counter_handover_delivers_order_and_job_once(client, env):
    _seed(env)
    client.post("/api/v1/workshop/jobs/J-1/qc?passed=true", headers=_headers(BENCH, ["WORKSHOP_STAFF"]))
    cashier = {**_headers(CASHIER, ["CASHIER"]), "Idempotency-Key": "deliver-key-1"}
    body = {
        "payment": {"method": "CASH", "amount": 1500},
        "handover": {"picked_up_by_name": "Synthetic Pickup"},
    }
    r = client.post("/api/v1/orders/O-1/deliver-with-payment", headers=cashier, json=body)
    assert r.status_code == 200, r.text
    order = _order(env)
    assert order["status"] == "DELIVERED"
    assert order.get("delivered_at")
    assert order["balance_due"] == 0
    assert [p["amount"] for p in order["payments"]] == [1500.0, 1500.0]
    assert order["handover_record"]["picked_up_by_name"] == "Synthetic Pickup"
    job = _job(env)
    assert job["status"] == "DELIVERED"
    assert job["picked_up_by_name"] == "Synthetic Pickup"
    history = [h["status"] for h in job.get("status_history") or []]
    assert history.count("DELIVERED") == 1

    # Lost response: the exact same request again.
    again = client.post("/api/v1/orders/O-1/deliver-with-payment", headers=cashier, json=body)
    assert again.status_code in (200, 400), again.text
    order2 = _order(env)
    assert [p["amount"] for p in order2["payments"]] == [1500.0, 1500.0]
    assert order2["handover_record"] == order["handover_record"]
    assert [h["status"] for h in _job(env).get("status_history") or []].count("DELIVERED") == 1

    # The workshop's own door afterwards is not a second handover.
    r = client.patch(
        "/api/v1/workshop/jobs/J-1/status",
        headers=_headers(MANAGER, ["STORE_MANAGER"]),
        json={"status": "DELIVERED", "picked_up_by_name": "second door"},
    )
    assert r.status_code == 400
    assert _job(env)["picked_up_by_name"] == "Synthetic Pickup"


def test_workshop_mark_delivered_delivers_the_order_too(client, env):
    # Codex batch-3 path: balance collected on Orders, the job READY, the
    # manager hands over from the Workshop screen.
    _seed(env, paid=3000.0, jobs=(("J-1", "READY"),))
    manager = _headers(MANAGER, ["STORE_MANAGER"])
    r = client.patch(
        "/api/v1/workshop/jobs/J-1/status",
        headers=manager,
        json={"status": "DELIVERED", "picked_up_by_name": "Synthetic Pickup"},
    )
    assert r.status_code == 200, r.text
    assert _job(env)["status"] == "DELIVERED"
    order = _order(env)
    assert order["status"] == "DELIVERED"
    assert order.get("delivered_at")
    assert order["handover_record"]["picked_up_by_name"] == "Synthetic Pickup"
    assert len(order["payments"]) == 2

    # Retry on both doors: refused, nothing rewritten.
    assert client.patch(
        "/api/v1/workshop/jobs/J-1/status", headers=manager, json={"status": "DELIVERED"}
    ).status_code == 400
    assert client.post(
        "/api/v1/orders/O-1/deliver", headers=_headers(CASHIER, ["CASHIER"]), json={}
    ).status_code == 400
    assert _order(env)["handover_record"] == order["handover_record"]
    assert len(_order(env)["payments"]) == 2
