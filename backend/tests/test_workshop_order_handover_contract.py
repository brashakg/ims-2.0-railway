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
    # Every other job door: label scan-advance and the lab-station scan read
    # the SAME in-memory jobs (lab_routing resolves the repo via dependencies).
    from api import dependencies
    from api.routers import labels

    monkeypatch.setattr(labels, "get_workshop_repository", lambda: wrepo)
    monkeypatch.setattr(labels, "get_db", lambda: None)
    monkeypatch.setattr(labels, "get_audit_repository", lambda: None)
    monkeypatch.setattr(dependencies, "get_workshop_repository", lambda: wrepo)
    monkeypatch.setattr(wm, "get_db", lambda: db)
    monkeypatch.setattr(wm, "get_audit_repository", lambda: None)

    async def _no_notify(job, user_id):
        return {"whatsapp_status": "SKIPPED"}

    monkeypatch.setattr(wm, "_perform_ready_notify", _no_notify)
    # Money side: record every credit decision and token spend (never a real
    # write); a token is single-use, exactly like the ApprovalEngine.
    from api.services import approvals, credit_limit

    spent = {"credit": [], "consumed": [], "valid": set()}

    def _credit(order, user, supplied_db):
        spent["credit"].append(order.get("order_id"))

    class _Engine:
        def __init__(self, db=None):
            pass

        def consume_approval(self, **kw):
            spent["consumed"].append(kw)
            token = kw.get("approval_token")
            if token in spent["valid"] and kw.get("expected_context") == {"order_id": "O-1"}:
                spent["valid"].discard(token)
                return {"ok": True}
            return {"ok": False, "error": "unknown or already used"}

    monkeypatch.setattr(credit_limit, "record_handover_credit", _credit)
    monkeypatch.setattr(approvals, "ApprovalEngine", _Engine)
    return {"db": db, "orders": orepo, "jobs": wrepo, "spent": spent}


def _seed(env, *, paid=1500.0, jobs=(("J-1", "COMPLETED"),), order_status="CONFIRMED", qc_done=(), **order_extra):
    env["orders"].create(
        {
            **order_extra,
            "order_id": "O-1",
            "order_number": "ORD-T-1",
            "store_id": STORE,
            "customer_id": "c-1",
            "customer_name": "Synthetic Customer",
            "status": order_status,
            "order_type": "prescription_order",
            "items": [
                {"item_type": "FRAME", "product_id": "p-f", "quantity": 1, "unit_price": 1000.0, "item_total": 1000.0},
                {"item_type": "LENS", "product_id": "p-l", "quantity": 2, "unit_price": 1000.0, "item_total": 2000.0},
            ],
            "grand_total": 3000.0,
            "amount_paid": paid,
            "balance_due": 3000.0 - paid,
            "payment_status": "PAID" if paid >= 3000 else ("PARTIAL" if paid else "UNPAID"),
            "payments": ([{"payment_id": "pay-adv", "method": "CASH", "amount": 1500.0}] if paid else [])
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
                "qc_passed": status in ("READY", "DELIVERED") or job_id in qc_done,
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


# ---------------------------------------------------------------------------
# Every job door (reviewer round 1): label scan-advance, lab-station scans and
# the QC checklist carry the order exactly like QC pass and the status PATCH.
# ---------------------------------------------------------------------------

def _mgr():
    return _headers(MANAGER, ["STORE_MANAGER"])


def _bench():
    return _headers(BENCH, ["WORKSHOP_STAFF"])


def _cashier():
    return _headers(CASHIER, ["CASHIER"])


def test_qc_checklist_pass_puts_the_order_on_the_counter_queue(client, env):
    _seed(env)
    r = client.post(
        "/api/v1/workshop/jobs/J-1/qc-checklist",
        headers=_bench(),
        json={"checklist": [{"key": "power", "label": "Power", "passed": True}]},
    )
    assert r.status_code == 200, r.text
    assert r.json()["order_status"] == "READY"
    assert _job(env)["status"] == "READY"
    assert _order(env)["status"] == "READY"


def test_label_scan_advance_ready_then_pickup_delivers_order_and_job_once(client, env):
    _seed(env, paid=3000.0, qc_done=("J-1",))
    r = client.post("/api/v1/workshop/jobs/J-1/scan-advance", headers=_bench(), json={"scanned_code": "WS-J-1", "station": "QC"})
    assert r.status_code == 200 and r.json()["ok"] is True, r.text
    assert r.json()["order_status"] == "READY"
    assert (_job(env)["status"], _order(env)["status"]) == ("READY", "READY")

    r = client.post("/api/v1/workshop/jobs/J-1/scan-advance", headers=_cashier(), json={"scanned_code": "WS-J-1", "station": "PICKUP"})
    assert r.status_code == 200 and r.json()["ok"] is True, r.text
    assert r.json()["order_status"] == "DELIVERED"
    order = _order(env)
    assert order["status"] == "DELIVERED" and order.get("delivered_at")
    job = _job(env)
    assert job["status"] == "DELIVERED"
    assert [h["status"] for h in job.get("status_history") or []].count("DELIVERED") == 1
    assert len(order["payments"]) == 2 and env["spent"]["credit"] == []


def test_lab_station_dispatch_then_pickup_carries_the_order(client, env):
    _seed(env, paid=3000.0, qc_done=("J-1",))
    env["jobs"].update("J-1", {"current_station": "QC_LAB", "status": "COMPLETED"})
    r = client.post("/api/v1/workshop/scan", headers=_bench(), json={"scanned_code": "WS-J-1", "station_code": "DISPATCH"})
    assert r.status_code == 200 and r.json()["ok"] is True, r.text
    assert r.json()["advanced_status"] == "READY" and r.json()["order_status"] == "READY"
    assert (_job(env)["status"], _order(env)["status"]) == ("READY", "READY")

    r = client.post("/api/v1/workshop/scan", headers=_cashier(), json={"scanned_code": "WS-J-1", "station_code": "PICKUP"})
    assert r.status_code == 200 and r.json()["ok"] is True, r.text
    assert r.json()["advanced_status"] == "DELIVERED" and r.json()["order_status"] == "DELIVERED"
    order = _order(env)
    assert order["status"] == "DELIVERED" and order.get("delivered_at")
    assert _job(env)["status"] == "DELIVERED"
    assert [h["status"] for h in _job(env).get("status_history") or []].count("DELIVERED") == 1


# ---------------------------------------------------------------------------
# Refused BEFORE the job write: an order on hold never splits from its job.
# ---------------------------------------------------------------------------


def test_held_order_refuses_every_job_delivered_door_before_the_write(client, env):
    _seed(env, paid=3000.0, jobs=(("J-1", "READY"),), rx_pending=True, fulfillment_hold=True)
    r = client.patch("/api/v1/workshop/jobs/J-1/status", headers=_mgr(), json={"status": "DELIVERED"})
    assert r.status_code == 400, r.text
    r = client.post("/api/v1/workshop/jobs/J-1/scan-advance", headers=_mgr(), json={"scanned_code": "WS-J-1", "station": "PICKUP"})
    assert r.json()["ok"] is False and r.json()["reason"] == "ORDER_ON_HOLD", r.text
    env["jobs"].update("J-1", {"current_station": "DISPATCH"})
    r = client.post("/api/v1/workshop/scan", headers=_mgr(), json={"scanned_code": "WS-J-1", "station_code": "PICKUP"})
    assert r.json()["status_gate_blocked"] == "ORDER_ON_HOLD", r.text
    job, order = _job(env), _order(env)
    assert job["status"] == "READY" and not job.get("delivered_at")
    assert order["status"] == "CONFIRMED" and not order.get("delivered_at")


def test_a_pickup_phone_the_handover_record_refuses_is_refused_at_the_job_door(client, env):
    _seed(env, paid=3000.0, jobs=(("J-1", "READY"),), order_status="READY")
    r = client.patch(
        "/api/v1/workshop/jobs/J-1/status",
        headers=_mgr(),
        json={"status": "DELIVERED", "picked_up_by_phone": "+91 98765 43210 / 98765 00000"},
    )
    assert r.status_code == 422, r.text
    assert _job(env)["status"] == "READY"
    assert _order(env)["status"] == "READY"


def test_a_shipped_order_is_left_to_the_courier_door(client, env):
    _seed(env, paid=3000.0, jobs=(("J-1", "READY"),), order_status="SHIPPED")
    r = client.patch("/api/v1/workshop/jobs/J-1/status", headers=_mgr(), json={"status": "DELIVERED"})
    assert r.status_code == 200, r.text
    assert r.json()["order_status"] == "SHIPPED"
    assert _job(env)["status"] == "DELIVERED"
    order = _order(env)
    assert order["status"] == "SHIPPED" and not order.get("delivered_at")


# ---------------------------------------------------------------------------
# Money: the job door's decision is the order's - taken once, never skipped.
# ---------------------------------------------------------------------------


def test_balance_due_workshop_staff_and_cashier_are_refused_nothing_moves(client, env):
    _seed(env, paid=1500.0, jobs=(("J-1", "READY"),), order_status="READY")
    r = client.patch("/api/v1/workshop/jobs/J-1/status", headers=_bench(), json={"status": "DELIVERED"})
    assert r.status_code == 403, r.text
    r = client.post("/api/v1/workshop/jobs/J-1/scan-advance", headers=_cashier(), json={"scanned_code": "WS-J-1", "station": "PICKUP"})
    assert r.json()["ok"] is False and r.json()["reason"] == "PAYMENT_DUE", r.text
    job, order = _job(env), _order(env)
    assert job["status"] == "READY" and not job.get("status_history")
    assert order["status"] == "READY" and order["balance_due"] == 1500.0
    assert env["spent"]["credit"] == []


@pytest.mark.parametrize("who", ["cashier", "manager"])
def test_lab_station_pickup_with_money_due_says_why_and_where_then_the_counter_delivers_once(client, env, who):
    # The station door carries no roles/token to the money rule (fail-closed),
    # so even a manager's PICKUP scan is held: the answer must SAY the handover
    # was not recorded, that money is due, and where to collect it.
    _seed(env, paid=1500.0, jobs=(("J-1", "READY"),), order_status="READY")
    env["jobs"].update("J-1", {"current_station": "DISPATCH"})
    headers = _cashier() if who == "cashier" else _mgr()
    r = client.post("/api/v1/workshop/scan", headers=headers, json={"scanned_code": "WS-J-1", "station_code": "PICKUP"})
    body = r.json()
    assert r.status_code == 200 and body["ok"] is True, r.text
    assert body["status_gate_blocked"] == "PAYMENT_DUE" and body["advanced_status"] is None
    from api.routers.workshop import SCAN_GATE_MESSAGES

    assert body["message"] != "Scanned in at Front-desk Pickup."
    assert "NOT handed over" in body["message"]
    assert SCAN_GATE_MESSAGES["PAYMENT_DUE"] in body["message"]
    assert "Delivery Counter" in body["message"]
    job, order = _job(env), _order(env)
    assert job["status"] == "READY" and not job.get("delivered_at")
    assert "DELIVERED" not in [h["status"] for h in job.get("status_history") or []]
    assert order["status"] == "READY" and order["balance_due"] == 1500.0
    assert [p["amount"] for p in order["payments"]] == [1500.0]
    assert env["spent"]["credit"] == [] and env["spent"]["consumed"] == []

    # The remedy the message names: the Delivery Counter takes the second 1500
    # and hands over order and job once - no extra tender, no credit row.
    r = client.post(
        "/api/v1/orders/O-1/deliver-with-payment",
        headers={**_cashier(), "Idempotency-Key": "deliver-after-held-scan"},
        json={"payment": {"method": "CARD", "amount": 1500}, "handover": {"picked_up_by_name": "Synthetic Pickup"}},
    )
    assert r.status_code == 200, r.text
    order = _order(env)
    assert order["status"] == "DELIVERED" and order["balance_due"] == 0
    assert [(p["method"], p["amount"]) for p in order["payments"]] == [("CASH", 1500.0), ("CARD", 1500.0)]
    assert _job(env)["status"] == "DELIVERED"
    assert [h["status"] for h in _job(env).get("status_history") or []].count("DELIVERED") == 1
    assert env["spent"]["credit"] == []


def test_lab_station_hold_is_never_reasonless_even_for_a_code_with_no_station_wording(client, env, monkeypatch):
    # The station door keeps its own short wording per hold code; a code it has
    # no wording for (a gate added later) must still say the status was held.
    from api.routers import workshop as wm

    _seed(env, paid=3000.0, jobs=(("J-1", "READY"),), order_status="READY")
    env["jobs"].update("J-1", {"current_station": "DISPATCH"})
    monkeypatch.setattr(wm, "evaluate_scan_transition_gate", lambda *a, **k: "A_GATE_ADDED_LATER")
    r = client.post("/api/v1/workshop/scan", headers=_cashier(), json={"scanned_code": "WS-J-1", "station_code": "PICKUP"})
    body = r.json()
    assert body["status_gate_blocked"] == "A_GATE_ADDED_LATER" and body["advanced_status"] is None
    assert "Status held" in body["message"]
    assert (_job(env)["status"], _order(env)["status"]) == ("READY", "READY")


def test_balance_due_manager_delivers_once_with_one_credit_decision(client, env):
    _seed(env, paid=1500.0, jobs=(("J-1", "READY"),), order_status="READY")
    r = client.patch("/api/v1/workshop/jobs/J-1/status", headers=_mgr(), json={"status": "DELIVERED"})
    assert r.status_code == 200, r.text
    assert r.json()["order_status"] == "DELIVERED"
    assert _order(env)["status"] == "DELIVERED"
    assert env["spent"]["credit"] == ["O-1"]  # the gate's decision, not a second one


def test_credit_delivery_token_is_spent_exactly_once_and_delivers_the_order(client, env):
    _seed(env, paid=1500.0, jobs=(("J-1", "READY"),), order_status="READY")
    env["spent"]["valid"].add("tok-1")
    r = client.post(
        "/api/v1/workshop/jobs/J-1/scan-advance",
        headers=_cashier(),
        json={"scanned_code": "WS-J-1", "station": "PICKUP", "approval_token": "tok-1"},
    )
    assert r.status_code == 200 and r.json()["ok"] is True, r.text
    assert r.json()["order_status"] == "DELIVERED"
    assert len(env["spent"]["consumed"]) == 1
    assert env["spent"]["credit"] == ["O-1"]
    order = _order(env)
    assert order["status"] == "DELIVERED"
    assert [h["status"] for h in _job(env).get("status_history") or []].count("DELIVERED") == 1


def test_an_order_the_gate_could_not_read_gets_the_money_rule_at_the_handover(client, env, monkeypatch):
    from api.routers.workshop import gates

    _seed(env, paid=0.0, jobs=(("J-1", "READY"),), order_status="READY")
    monkeypatch.setattr(gates, "_resolve_job_order", lambda job: None)
    r = client.patch("/api/v1/workshop/jobs/J-1/status", headers=_bench(), json={"status": "DELIVERED"})
    assert r.status_code == 200, r.text  # the job gate's own infrastructure fail-soft
    assert r.json()["order_status"] == "READY"
    assert "stayed READY" in r.json()["order_warning"]
    order = _order(env)
    assert order["status"] == "READY" and order["amount_paid"] == 0.0 and not order.get("delivered_at")
    assert env["spent"]["credit"] == []


# ---------------------------------------------------------------------------
# Partial pickup: a sibling still in the lab, then the counter finishes it.
# ---------------------------------------------------------------------------


def test_sibling_in_lab_then_qc_then_counter_handover_finishes_the_order(client, env):
    _seed(env, paid=3000.0, jobs=(("J-1", "READY"), ("J-2", "COMPLETED")))
    r = client.patch("/api/v1/workshop/jobs/J-1/status", headers=_mgr(), json={"status": "DELIVERED"})
    assert r.status_code == 200, r.text
    assert r.json()["order_status"] == "CONFIRMED" and "WS-J-2" in r.json()["order_warning"]
    assert _job(env)["status"] == "DELIVERED"
    assert _order(env)["status"] == "CONFIRMED"

    r = client.post("/api/v1/workshop/jobs/J-2/qc?passed=true", headers=_bench())
    assert r.status_code == 200, r.text
    assert r.json()["order_status"] == "READY"

    r = client.post("/api/v1/orders/O-1/deliver", headers=_cashier(), json={"handover": {"picked_up_by_name": "Synthetic Pickup"}})
    assert r.status_code == 200, r.text
    assert _order(env)["status"] == "DELIVERED"
    j2 = _job(env, "J-2")
    assert j2["status"] == "DELIVERED" and j2["picked_up_by_name"] == "Synthetic Pickup"
    assert [h["status"] for h in _job(env).get("status_history") or []].count("DELIVERED") == 1


# ---------------------------------------------------------------------------
# Concurrency: two doors racing for the same job land ONE handover.
# ---------------------------------------------------------------------------


def test_order_handover_never_re_delivers_a_job_a_door_delivered_meanwhile(env):
    from api.routers.orders.delivery import _deliver_ready_jobs, HandoverDetails

    _seed(env, paid=3000.0, jobs=(("J-1", "READY"),), order_status="DELIVERED")
    stale = dict(_job(env))
    env["jobs"].update_status("J-1", "DELIVERED", MANAGER, picked_up_by_name="Workshop Pickup")
    env["jobs"].find_by_order = lambda order_id: [stale]  # the read just before the other door won
    _deliver_ready_jobs(_order(env), {"user_id": CASHIER}, HandoverDetails(picked_up_by_name="Counter Pickup"))
    job = _job(env)
    assert job["picked_up_by_name"] == "Workshop Pickup"
    assert [h["status"] for h in job.get("status_history") or []].count("DELIVERED") == 1


def test_workshop_mark_delivered_loses_to_a_counter_handover_that_landed_first(client, env, monkeypatch):
    _seed(env, paid=3000.0, jobs=(("J-1", "READY"),), order_status="READY")
    stale = dict(_job(env))
    env["jobs"].update_status("J-1", "DELIVERED", CASHIER, picked_up_by_name="Counter Pickup")
    real = env["jobs"].find_by_id
    reads = {"n": 0}

    def first_read_stale(job_id):
        reads["n"] += 1
        return dict(stale) if reads["n"] == 1 else real(job_id)

    monkeypatch.setattr(env["jobs"], "find_by_id", first_read_stale)
    r = client.patch(
        "/api/v1/workshop/jobs/J-1/status",
        headers=_mgr(),
        json={"status": "DELIVERED", "picked_up_by_name": "Second Door"},
    )
    assert r.status_code == 409, r.text
    job = real("J-1")
    assert job["picked_up_by_name"] == "Counter Pickup"
    assert [h["status"] for h in job.get("status_history") or []].count("DELIVERED") == 1


def _counter_lands_inside_the_write(env):
    """The counter's handover lands in the true concurrent window: AFTER this
    door's own update_status read the job (still READY) and BEFORE its write.
    Only the write's compare-and-set filter can stop the door now - the Python
    pre-check inside update_status sees the stale READY copy."""
    jobs = env["jobs"]
    real_update_status = jobs.update_status
    state = {"raced": False}

    def racing(job_id, *args, **kwargs):
        if state["raced"]:
            return real_update_status(job_id, *args, **kwargs)
        state["raced"] = True
        stale = dict(jobs.find_by_id(job_id))
        real_update_status(job_id, "DELIVERED", CASHIER, "counter handover", picked_up_by_name="Counter Pickup")
        env["orders"].update("O-1", {"status": "DELIVERED"})
        jobs.find_by_id = lambda _jid: dict(stale)
        try:
            return real_update_status(job_id, *args, **kwargs)
        finally:
            del jobs.find_by_id

    jobs.update_status = racing


def _one_counter_handover(env):
    job = _job(env)
    delivered = [h for h in job.get("status_history") or [] if h["status"] == "DELIVERED"]
    assert [h.get("by_user") for h in delivered] == [CASHIER], delivered
    assert job["picked_up_by_name"] == "Counter Pickup"


def test_status_patch_loses_to_a_counter_handover_inside_its_write(client, env):
    _seed(env, paid=3000.0, jobs=(("J-1", "READY"),), order_status="READY")
    _counter_lands_inside_the_write(env)
    r = client.patch("/api/v1/workshop/jobs/J-1/status", headers=_mgr(),
                     json={"status": "DELIVERED", "picked_up_by_name": "Second Door"})
    assert r.status_code == 409, r.text
    _one_counter_handover(env)


def test_label_pickup_scan_loses_to_a_counter_handover_inside_its_write(client, env):
    _seed(env, paid=3000.0, jobs=(("J-1", "READY"),), order_status="READY")
    _counter_lands_inside_the_write(env)
    r = client.post("/api/v1/workshop/jobs/J-1/scan-advance", headers=_cashier(),
                    json={"scanned_code": "WS-J-1", "station": "PICKUP"})
    assert r.json()["ok"] is False and r.json()["reason"] == "STATUS_CHANGED", r.text
    assert "order_status" not in r.json()  # no order sync on a refused write
    _one_counter_handover(env)


def test_lab_station_pickup_loses_to_a_counter_handover_inside_its_write(client, env):
    _seed(env, paid=3000.0, jobs=(("J-1", "READY"),), order_status="READY")
    env["jobs"].update("J-1", {"current_station": "DISPATCH"})
    _counter_lands_inside_the_write(env)
    r = client.post("/api/v1/workshop/scan", headers=_cashier(),
                    json={"scanned_code": "WS-J-1", "station_code": "PICKUP"})
    body = r.json()
    assert body["status_gate_blocked"] == "STATUS_CHANGED", r.text
    assert body["advanced_status"] is None and "order_status" not in body
    _one_counter_handover(env)


# ---------------------------------------------------------------------------
# A failed re-QC sends the job back to the bench: the order leaves the
# pickup queue with it, and comes back when the rework passes QC.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("door", ["qc", "qc-checklist"])
def test_failed_re_qc_takes_the_order_off_the_counter_queue_until_qc_passes(client, env, door):
    _seed(env, paid=3000.0, jobs=(("J-1", "READY"),), order_status="READY")
    if door == "qc":
        r = client.post("/api/v1/workshop/jobs/J-1/qc?passed=false", headers=_bench())
    else:
        r = client.post("/api/v1/workshop/jobs/J-1/qc-checklist", headers=_bench(),
                        json={"checklist": [{"key": "power", "label": "Power", "passed": False}]})
    assert r.status_code == 200, r.text
    assert r.json()["order_status"] == "PROCESSING"
    assert "taken off the pickup queue" in r.json()["order_warning"]
    assert (_job(env)["status"], _order(env)["status"]) == ("QC_FAILED", "PROCESSING")
    # Off the counter: the deliver door refuses it.
    assert client.post("/api/v1/orders/O-1/deliver", headers=_cashier(), json={}).status_code == 400
    assert _order(env)["status"] == "PROCESSING"

    r = client.post("/api/v1/workshop/jobs/J-1/qc?passed=true", headers=_bench())
    assert r.status_code == 200, r.text
    assert (_job(env)["status"], _order(env)["status"]) == ("READY", "READY")


def test_a_failed_qc_leaves_an_order_that_was_not_ready_alone(client, env):
    _seed(env)
    r = client.post("/api/v1/workshop/jobs/J-1/qc?passed=false", headers=_bench())
    assert r.status_code == 200, r.text
    assert r.json()["order_status"] == "CONFIRMED" and "order_warning" not in r.json()
    assert _order(env)["status"] == "CONFIRMED"


# ---------------------------------------------------------------------------
# DEC05-WORKSHOP-01 boundary: Sales confirms the fitting (the Orders action's
# door); Workshop staff can never self-confirm it; a foreign shop is refused.
# ---------------------------------------------------------------------------


def _fitting():
    return {
        "fitting_details": {"dia": "65", "b_size": "35", "dbl": "18", "confirmed_by_sales": True}
    }


def test_fitting_confirmation_sales_yes_workshop_staff_never(client, env):
    _seed(env, jobs=(("J-1", "PENDING"),))
    env["jobs"].update("J-1", {"fitting_details": {"confirmed_by_sales": False}})
    r = client.patch("/api/v1/workshop/jobs/J-1/fitting-details", headers=_bench(), json=_fitting())
    assert r.status_code == 403, r.text
    assert _job(env)["fitting_details"]["confirmed_by_sales"] is False

    from api.routers.auth import create_access_token

    foreign = {"Authorization": "Bearer " + create_access_token({
        "user_id": "u-sales-b", "username": "u-sales-b", "roles": ["SALES_STAFF"],
        "store_ids": ["BV-OTHER-02"], "active_store_id": "BV-OTHER-02",
    })}
    r = client.patch("/api/v1/workshop/jobs/J-1/fitting-details", headers=foreign, json=_fitting())
    assert r.status_code in (403, 404), r.text
    assert _job(env)["store_id"] == STORE  # the job exists; the refusal is the shop boundary
    assert _job(env)["fitting_details"]["confirmed_by_sales"] is False

    r = client.patch(
        "/api/v1/workshop/jobs/J-1/fitting-details",
        headers=_headers("u-sales", ["SALES_STAFF"]),
        json=_fitting(),
    )
    assert r.status_code == 200, r.text
    assert _job(env)["fitting_details"]["confirmed_by_sales"] is True


# ---------------------------------------------------------------------------
# Residual pass (r3): a failed re-QC racing a counter handover, and the
# job-to-order write path across the shop boundary.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("door", ["qc", "qc-checklist"])
def test_failed_re_qc_loses_to_a_counter_handover_inside_its_write(client, env, door):
    """The QC door read the job READY; the counter hands over inside its
    write. The QC write is compare-and-set on READY, so the DELIVERED job is
    never rewritten to QC_FAILED, carries no record of the refused attempt,
    and the bench is told loudly."""
    _seed(env, paid=3000.0, jobs=(("J-1", "READY"),), order_status="READY")
    qc_before = _qc_fields(_job(env))
    _counter_lands_inside_the_write(env)
    if door == "qc":
        r = client.post("/api/v1/workshop/jobs/J-1/qc?passed=false", headers=_bench())
    else:
        r = client.post("/api/v1/workshop/jobs/J-1/qc-checklist", headers=_bench(),
                        json={"checklist": [{"key": "power", "label": "Power", "passed": False}]})
    assert r.status_code == 409, r.text
    assert "handed over to the customer" in r.json()["detail"]
    assert "Nothing was recorded" in r.json()["detail"]
    job = _job(env)
    assert job["status"] == "DELIVERED"
    assert [h["status"] for h in job.get("status_history") or []] == ["DELIVERED"]
    _no_qc_record(job, qc_before)
    _one_counter_handover(env)
    assert _order(env)["status"] == "DELIVERED"


_QC_FIELDS = ("qc_passed", "qc_notes", "qc_by", "qc_at", "qc_waived", "qc_checklist", "qc_history")


def _qc_fields(job):
    return {k: job.get(k) for k in _QC_FIELDS}


def _no_qc_record(job, qc_before):
    """The refused QC attempt left no trace: no failed qc_passed, no bench
    qc_by, no new qc_history entry (the 409 says nothing was recorded)."""
    assert _qc_fields(job) == qc_before, _qc_fields(job)


def _counter_lands_before_the_qc_write(env):
    """The counter's handover lands after EVERY read the QC path makes (the
    door's, add_qc_result's qc_history read, update_status's pre-check) and
    just before the write that carries the QC fields hits storage. Only that
    write's compare-and-set filter can stop it."""
    jobs = env["jobs"]
    real_update = jobs.update
    real_update_status = jobs.update_status
    state = {"raced": False}

    def racing(job_id, data, *args, **kwargs):
        if not state["raced"] and "qc_passed" in data:
            state["raced"] = True
            real_update_status(job_id, "DELIVERED", CASHIER, "counter handover", picked_up_by_name="Counter Pickup")
            env["orders"].update("O-1", {"status": "DELIVERED"})
        return real_update(job_id, data, *args, **kwargs)

    jobs.update = racing


@pytest.mark.parametrize("door", ["qc", "qc-checklist"])
def test_failed_re_qc_loses_to_a_counter_handover_before_its_qc_write(client, env, door):
    """The counter hands over before the QC fields are written: nothing of the
    failed attempt is stored on the DELIVERED job (qc_passed / qc_by /
    qc_history unchanged), the bench gets 409, one counter handover."""
    _seed(env, paid=3000.0, jobs=(("J-1", "READY"),), order_status="READY")
    qc_before = _qc_fields(_job(env))
    _counter_lands_before_the_qc_write(env)
    if door == "qc":
        r = client.post("/api/v1/workshop/jobs/J-1/qc?passed=false", headers=_bench())
    else:
        r = client.post("/api/v1/workshop/jobs/J-1/qc-checklist", headers=_bench(),
                        json={"checklist": [{"key": "power", "label": "Power", "passed": False}]})
    assert r.status_code == 409, r.text
    assert "Nothing was recorded" in r.json()["detail"]
    job = _job(env)
    assert job["status"] == "DELIVERED"
    assert [h["status"] for h in job.get("status_history") or []] == ["DELIVERED"]
    _no_qc_record(job, qc_before)
    _one_counter_handover(env)
    assert _order(env)["status"] == "DELIVERED"


def test_failed_qc_on_a_job_whose_order_was_already_handed_over_is_loud(client, env):
    """Order DELIVERED, its job still on the shelf (READY): a failed QC
    leaves the order alone but says the customer has the goods."""
    _seed(env, paid=3000.0, jobs=(("J-1", "READY"),), order_status="DELIVERED")
    r = client.post("/api/v1/workshop/jobs/J-1/qc?passed=false", headers=_bench())
    assert r.status_code == 200, r.text
    assert r.json()["order_status"] == "DELIVERED"
    assert "customer has the goods" in r.json()["order_warning"]
    assert _order(env)["status"] == "DELIVERED"


FOREIGN = "BV-OTHER-02"

_FOREIGN_DOORS = {
    "qc-pass": ("post", "/api/v1/workshop/jobs/J-1/qc?passed=true", None, "_bench"),
    "qc-checklist-pass": ("post", "/api/v1/workshop/jobs/J-1/qc-checklist",
                          {"checklist": [{"key": "power", "label": "Power", "passed": True}]}, "_bench"),
    "status-ready": ("patch", "/api/v1/workshop/jobs/J-1/status", {"status": "READY"}, "_mgr"),
    "status-delivered": ("patch", "/api/v1/workshop/jobs/J-1/status",
                         {"status": "DELIVERED", "picked_up_by_name": "Somebody"}, "_mgr"),
    "label-pickup": ("post", "/api/v1/workshop/jobs/J-1/scan-advance",
                     {"scanned_code": "WS-J-1", "station": "PICKUP"}, "_cashier"),
    "lab-pickup": ("post", "/api/v1/workshop/scan",
                   {"scanned_code": "WS-J-1", "station_code": "PICKUP"}, "_cashier"),
}


@pytest.mark.parametrize("door", sorted(_FOREIGN_DOORS))
def test_a_job_door_never_writes_a_foreign_shop_order(client, env, door):
    """A job stamped with this shop but attached to ANOTHER shop's order (the
    cross-shop row the cloned fixture holds): every job door that would now
    write the linked order as the job-door user refuses before any write -
    the job is out of reach (THE store rule of a job is its own shop AND its
    order's shop). The foreign order is unchanged in storage: status, money,
    no delivery stamp, no handover record; the job did not move either."""
    start = "COMPLETED" if door.startswith(("qc", "status-ready")) else "READY"
    _seed(env, paid=3000.0, jobs=(("J-1", start),),
          order_status="CONFIRMED" if start == "COMPLETED" else "READY")
    env["jobs"].update("J-1", {"current_station": "DISPATCH"})
    env["orders"].update("O-1", {"store_id": FOREIGN})
    before = dict(_order(env))
    method, url, body, who = _FOREIGN_DOORS[door]
    headers = globals()[who]()
    r = getattr(client, method)(url, headers=headers, **({"json": body} if body is not None else {}))
    order = _order(env)
    for key in ("status", "store_id", "amount_paid", "balance_due", "payments"):
        assert order.get(key) == before.get(key), (key, r.text)
    assert not order.get("delivered_at") and not order.get("handover_record"), r.text
    assert _job(env)["status"] == start, r.text
    assert "order_status" not in (r.json() if r.headers.get("content-type", "").startswith("application/json") else {}), r.text
    assert r.status_code in (200, 403, 404), r.text


@pytest.mark.parametrize("door", ["qc-pass", "status-delivered"])
def test_the_order_write_itself_refuses_a_foreign_shop_order(client, env, monkeypatch, door):
    """Defence in depth on the new job-to-order write path: even with the
    job-reach rule out of the way (a future door that forgets it), the job
    door's order write runs as the job-door user through mark_ready /
    _deliver, whose store guard refuses another shop's order. The job may
    move; the foreign order is unchanged in storage and the response says
    so (order_warning)."""
    from api.routers.workshop import helpers

    monkeypatch.setattr(helpers, "_job_in_reach", lambda job, user: bool(job))
    start = "COMPLETED" if door == "qc-pass" else "READY"
    _seed(env, paid=3000.0, jobs=(("J-1", start),),
          order_status="CONFIRMED" if start == "COMPLETED" else "READY")
    env["orders"].update("O-1", {"store_id": FOREIGN})
    before = dict(_order(env))
    method, url, body, who = _FOREIGN_DOORS[door]
    r = getattr(client, method)(url, headers=globals()[who](), **({"json": body} if body is not None else {}))
    order = _order(env)
    for key in ("status", "store_id", "amount_paid", "balance_due", "payments"):
        assert order.get(key) == before.get(key), (key, r.text)
    assert not order.get("delivered_at") and not order.get("handover_record"), r.text
    if r.status_code == 200:
        assert r.json().get("order_warning"), r.text
        assert r.json()["order_status"] == before["status"], r.text
    else:
        assert r.status_code in (403, 404), r.text
        assert _job(env)["status"] == start, r.text


def _seed_jobless(env, **extra):
    """A paid lens order with NO workshop job (the job auto-create failed)."""
    _seed(env, paid=3000.0, jobs=(("J-1", "COMPLETED"),), **extra)
    env["db"].get_collection("workshop_jobs").delete_many({})
    env["db"].get_collection("orders").update_one({"order_id": "O-1"}, {"$set": {"workshop_job_id": None}})


def test_a_lens_order_with_no_workshop_job_is_never_marked_ready(client, env):
    """Residual r3: /ready passed an un-QC'd lens order that had no job (the QC
    gate checks linked jobs only), and /deliver then handed it over."""
    _seed_jobless(env)
    r = client.post("/api/v1/orders/O-1/ready", headers=_cashier())
    assert r.status_code == 400, r.text
    assert "workshop job" in r.json()["detail"]
    assert _order(env)["status"] == "CONFIRMED"
    d = client.post("/api/v1/orders/O-1/deliver", headers=_cashier())
    assert d.status_code == 400, d.text
    assert _order(env)["status"] == "CONFIRMED"
    assert not _order(env).get("delivered_at")
    # The list/detail read tells the screen, so it never offers the button.
    got = client.get("/api/v1/orders/O-1", headers=_cashier()).json()
    assert got["needsWorkshopJobFirst"] is True and not got.get("workshop_job_id")


def test_a_no_lens_order_with_no_job_still_marks_ready(client, env):
    """A frame-only sale with no Rx needs no lab: /ready is its door (D157)."""
    _seed_jobless(env)
    env["db"].get_collection("orders").update_one(
        {"order_id": "O-1"},
        {"$set": {"items": [{"item_type": "FRAME", "product_id": "p-f", "quantity": 1,
                             "unit_price": 3000.0, "item_total": 3000.0}],
                  "order_type": "quick_sale"}},
    )
    r = client.post("/api/v1/orders/O-1/ready", headers=_cashier())
    assert r.status_code == 200, r.text
    assert _order(env)["status"] == "READY"
    assert client.get("/api/v1/orders/O-1", headers=_cashier()).json()["needsWorkshopJobFirst"] is False


def _assert_never_handed_over(client, env):
    r = client.post("/api/v1/orders/O-1/ready", headers=_cashier())
    assert r.status_code == 400, r.text
    assert "workshop job" in r.json()["detail"]
    d = client.post("/api/v1/orders/O-1/deliver", headers=_cashier())
    assert d.status_code == 400, d.text
    assert _order(env)["status"] == "CONFIRMED"
    assert not _order(env).get("delivered_at")
    assert client.get("/api/v1/orders/O-1", headers=_cashier()).json()["needsWorkshopJobFirst"] is True


@pytest.mark.parametrize("frame_rx", [None, "rx-1"])
def test_a_frame_rx_order_with_no_workshop_job_is_never_marked_ready(client, env, frame_rx):
    """Residual rr4: a Billing frame + Rx sale (no lens line) is a
    prescription_order. Billed before the till sent the Rx on the frame line,
    the stored order carried the Rx nowhere and passed /ready and /deliver with
    no job and no QC. The order type counts as the Rx; the till now also
    stores the Rx on the frame line (frame_rx)."""
    _seed_jobless(env)
    env["db"].get_collection("orders").update_one(
        {"order_id": "O-1"},
        {"$set": {"items": [{"item_type": "FRAME", "product_id": "p-f", "quantity": 1,
                             "unit_price": 3000.0, "item_total": 3000.0,
                             "prescription_id": frame_rx}],
                  "order_type": "prescription_order"}},
    )
    _assert_never_handed_over(client, env)


def test_the_safety_net_makes_a_frame_rx_order_its_job_with_the_frame_rx(env, monkeypatch):
    """The confirm safety net uses the same rule: the missing job is created,
    carrying the Rx the till stored on the frame line."""
    from api import dependencies
    from api.routers.orders.workshop import ensure_workshop_job

    monkeypatch.setattr(dependencies, "get_prescription_repository",
                        lambda: _RxRepo({"rx-1": {"prescription_id": "rx-1", "customer_id": "c-1"}}))
    _seed_jobless(env)
    env["db"].get_collection("orders").update_one(
        {"order_id": "O-1"},
        {"$set": {"items": [{"item_type": "FRAME", "product_id": "p-f", "quantity": 1,
                             "unit_price": 3000.0, "prescription_id": "rx-1"}],
                  "order_type": "prescription_order"}},
    )
    job_id = ensure_workshop_job(_order(env), "u-test", env["jobs"], env["orders"])
    assert job_id and _job(env, job_id)["prescription_id"] == "rx-1"
    assert _order(env)["workshop_job_id"] == job_id


def test_a_lens_order_whose_only_job_was_cancelled_is_never_marked_ready(client, env):
    """Residual rr4: a cancelled job is skipped by the QC gate, so a lens order
    whose only job a manager cancelled went READY and DELIVERED un-QC'd through
    the Orders 'Mark ready' button (the pointer still named the job)."""
    _seed(env, paid=3000.0, jobs=(("J-1", "PENDING"),))
    r = client.patch("/api/v1/workshop/jobs/J-1/status", json={"status": "CANCELLED"}, headers=_mgr())
    assert r.status_code == 200, r.text
    assert _job(env)["status"] == "CANCELLED" and _order(env)["status"] == "CONFIRMED"
    assert _order(env)["workshop_job_id"] == "J-1"
    _assert_never_handed_over(client, env)


def test_a_counter_sunglass_take_away_for_a_customer_with_an_rx_is_handed_over_with_no_job(client, env):
    """Residual rr5: the General Counter rings plain sunglasses as a quick sale
    for a customer whose Rx was picked on Billing (shared store). The till's
    body carries NO line Rx on a quick sale (orderPayload.orderLinesOf), so the
    confirm safety net makes no job and handOverTakeaway's /ready + /deliver
    hand the paid sale over at the till (owner 09-04 counter take-away rule)."""
    from api.routers.orders.workshop import ensure_workshop_job

    _seed_jobless(env)
    env["db"].get_collection("orders").update_one(
        {"order_id": "O-1"},
        {"$set": {"items": [{"item_type": "SUNGLASS", "product_id": "p-s", "quantity": 1,
                             "unit_price": 3000.0, "item_total": 3000.0}],
                  "order_type": "quick_sale"}},
    )
    assert ensure_workshop_job(_order(env), "u-test", env["jobs"], env["orders"]) is None
    assert client.get("/api/v1/orders/O-1", headers=_cashier()).json()["needsWorkshopJobFirst"] is False
    r = client.post("/api/v1/orders/O-1/ready", headers=_cashier())
    assert r.status_code == 200, r.text
    d = client.post("/api/v1/orders/O-1/deliver", headers=_cashier())
    assert d.status_code == 200, d.text
    assert _order(env)["status"] == "DELIVERED" and _order(env).get("delivered_at")
    assert env["db"].get_collection("workshop_jobs").count_documents({}) == 0
    assert [p["amount"] for p in _order(env)["payments"]] == [1500.0, 1500.0]


# ---------------------------------------------------------------------------
# Residual rr2 (must_fix): the Delivery Counter finds the order by the JOB CARD
# number. Codex's Cashier searched the job number, the order number and the
# phone; the printed job card's barcode IS the job number and the counter says
# "Scan a job card", but the queue search matched order fields only.
# ---------------------------------------------------------------------------


@pytest.fixture
def counter_search(env, monkeypatch):
    """The counter's ?q= search for a non-admin reads the customer book (the
    named-customer rule); give it a real, strict, empty one."""
    from api.routers import orders as om
    from database.repositories.customer_repository import CustomerRepository

    customers = CustomerRepository(env["db"].get_collection("customers"))
    monkeypatch.setattr(om, "get_customer_repository", lambda: customers)
    return env


def _queue(client, q, headers=None):
    r = client.get("/api/v1/orders/pending/delivery", params={"q": q}, headers=headers or _cashier())
    assert r.status_code == 200, r.text
    return [o["id"] for o in r.json()["orders"]]


def _ready_order_with_phone(env, client):
    _seed(env, customer_phone="9000000001")
    r = client.post("/api/v1/workshop/jobs/J-1/qc?passed=true", headers=_headers(BENCH, ["WORKSHOP_STAFF"]))
    assert r.status_code == 200, r.text
    assert _order(env)["status"] == "READY" and _job(env)["job_number"] == "WS-J-1"


def test_the_delivery_counter_finds_the_order_by_job_card_number_order_number_and_phone(client, counter_search):
    """Codex's three probes, as the Cashier, after QC READY with 1500 due."""
    env = counter_search
    _ready_order_with_phone(env, client)
    # The surface's first step (a direct read of the scanned text) is not an
    # order id, so it falls to the queue search - which must find it.
    assert client.get("/api/v1/orders/WS-J-1", headers=_cashier()).status_code == 404
    assert _queue(client, "WS-J-1") == ["O-1"]
    assert _queue(client, "ws-j-1") == ["O-1"]  # typed, not scanned
    assert _queue(client, "ORD-T-1") == ["O-1"]
    assert _queue(client, "9000000001") == ["O-1"]
    # One row, never the same order twice, and nothing moved.
    assert _order(env)["status"] == "READY" and _order(env)["amount_paid"] == 1500.0
    # The Orders search shares the matcher.
    s = client.get("/api/v1/orders/search", params={"q": "WS-J-1"}, headers=_cashier())
    assert s.status_code == 200 and [o["id"] for o in s.json()["orders"]] == ["O-1"]


def test_a_job_number_names_one_job_exactly_and_only_an_order_awaiting_collection(client, counter_search):
    env = counter_search
    _seed(env, jobs=(("J-1", "PENDING"),))
    # Still in the lab: the order is not awaiting collection, so not on the queue.
    assert _order(env)["status"] == "CONFIRMED"
    assert _queue(client, "WS-J-1") == []
    env["orders"].update("O-1", {"status": "READY"})
    assert _queue(client, "WS-J-1") == ["O-1"]
    # Exact only: a fragment of a job number is not a lookup (no browsing by it).
    assert _queue(client, "WS-J") == []
    assert _queue(client, "WS-J-1 extra") == []


def test_a_job_number_never_shows_an_order_of_another_shop(client, counter_search):
    """Same store rule as the search it joins: the ORDER's shop decides."""
    env = counter_search
    _seed(env, order_status="READY", jobs=(("J-1", "READY"),))
    env["orders"].update("O-1", {"store_id": "BV-OTHER-99"})
    assert _queue(client, "WS-J-1") == []
    s = client.get("/api/v1/orders/search", params={"q": "WS-J-1"}, headers=_cashier())
    assert s.status_code == 200 and s.json()["orders"] == []


def test_a_job_card_older_than_the_browse_window_is_still_found_by_its_exact_number(client, counter_search):
    """A pair uncollected for 40 days is the one the counter most needs; an
    exact job number is a single-record lookup, never a browse."""
    from datetime import datetime, timedelta

    env = counter_search
    _seed(env, order_status="READY", jobs=(("J-1", "READY"),))
    env["db"].get_collection("orders").update_one(
        {"order_id": "O-1"}, {"$set": {"created_at": datetime.now() - timedelta(days=40)}}
    )
    assert _queue(client, "ORD-T-1") == []  # browsing by order number stays clamped
    assert _queue(client, "WS-J-1") == ["O-1"]


def test_an_unreadable_job_is_a_failed_search_never_nothing_awaiting_collection(client, counter_search, monkeypatch):
    env = counter_search
    _seed(env, order_status="READY", jobs=(("J-1", "READY"),))

    def _down(*a, **k):
        raise RuntimeError("workshop_jobs unreadable")

    monkeypatch.setattr(env["jobs"].collection, "find_one", _down)
    r = client.get("/api/v1/orders/pending/delivery", params={"q": "WS-J-1"}, headers=_cashier())
    assert r.status_code == 503, r.text


def test_the_fitting_action_job_read_is_503_on_a_failed_read_and_404_only_when_absent(client, env, monkeypatch):
    """Orders' fitting action (Sales' only fitting door) hides itself on 404
    and shows "could not check - Try again" on anything else. So GET
    /workshop/jobs/{id} must never turn a failed job read into 404."""
    from api.routers import workshop as wm

    _seed(env, jobs=(("J-1", "PENDING"),))
    sales = _headers("u-sales", ["SALES_STAFF"])
    assert client.get("/api/v1/workshop/jobs/J-1", headers=sales).status_code == 200
    assert client.get("/api/v1/workshop/jobs/J-NONE", headers=sales).status_code == 404

    def _down(*a, **k):
        raise RuntimeError("workshop_jobs unreadable")

    monkeypatch.setattr(env["jobs"].collection, "find_one", _down)
    r = client.get("/api/v1/workshop/jobs/J-1", headers=sales)
    assert r.status_code == 503, r.text
    monkeypatch.setattr(wm, "get_workshop_repository", lambda: None)
    r = client.get("/api/v1/workshop/jobs/J-1", headers=sales)
    assert r.status_code == 503, r.text
    assert "status" not in r.json()


# ---------------------------------------------------------------------------
# Residual p3f2: an order that cannot follow its job is never silent, and the
# confirm safety net checks a frame/bill Rx like POST /workshop/jobs does.
# ---------------------------------------------------------------------------

def test_qc_pass_on_a_zero_advance_draft_order_says_take_the_payment_then_mark_ready(client, env):
    """A Billing optical sale rung 'Advance only' with no payment stays DRAFT
    but has its job. QC pass must not read as plain success: the counter cannot
    find a DRAFT order."""
    _seed(env, paid=0.0, order_status="DRAFT")
    r = client.post("/api/v1/workshop/jobs/J-1/qc?passed=true", headers=_bench())
    assert r.status_code == 200, r.text
    assert r.json()["order_status"] == "DRAFT"
    assert "not been confirmed yet" in r.json()["order_warning"]
    assert "take the advance on Orders to confirm it, then press Mark ready" in r.json()["order_warning"]
    assert _job(env)["status"] == "READY"
    order = _order(env)
    assert order["status"] == "DRAFT" and order["amount_paid"] == 0.0 and order["payments"] == []


def test_qc_pass_on_a_paid_draft_never_says_there_was_no_payment(client, env):
    """A DRAFT can hold a tender (its door's confirm failed; the hourly repair
    confirms it). The warning must not send staff to collect again."""
    _seed(env, paid=1500.0, order_status="DRAFT")
    r = client.post("/api/v1/workshop/jobs/J-1/qc?passed=true", headers=_bench())
    assert r.status_code == 200, r.text
    warning = r.json()["order_warning"]
    assert "no payment" not in warning and "take the" not in warning, warning
    assert "payment is on record" in warning and "confirmed automatically" in warning, warning
    assert len(_order(env)["payments"]) == 1


def test_a_paid_draft_refuses_every_job_delivered_door_before_the_write(client, env):
    """DRAFT + 1500 tender + job READY: the money gate passes (PARTIAL), so the
    DRAFT itself must refuse - or the job reads DELIVERED while the order stays
    DRAFT with no handover (the DEC05-WORKSHOP-02 split)."""
    _seed(env, paid=1500.0, order_status="DRAFT", jobs=(("J-1", "READY"),))
    r = client.patch("/api/v1/workshop/jobs/J-1/status", headers=_mgr(), json={"status": "DELIVERED"})
    assert r.status_code == 400, r.text
    detail = r.json().get("detail") or r.json().get("message") or r.text
    assert "not been confirmed yet" in str(detail) and "no payment" not in str(detail), r.text
    r = client.post("/api/v1/workshop/jobs/J-1/scan-advance", headers=_mgr(), json={"scanned_code": "WS-J-1", "station": "PICKUP"})
    assert r.json()["ok"] is False and r.json()["reason"] == "ORDER_NOT_CONFIRMED", r.text
    env["jobs"].update("J-1", {"current_station": "DISPATCH"})
    r = client.post("/api/v1/workshop/scan", headers=_mgr(), json={"scanned_code": "WS-J-1", "station_code": "PICKUP"})
    assert r.json()["status_gate_blocked"] == "ORDER_NOT_CONFIRMED", r.text
    job, order = _job(env), _order(env)
    assert job["status"] == "READY" and not job.get("delivered_at")
    assert order["status"] == "DRAFT" and not order.get("delivered_at")
    assert len(order["payments"]) == 1 and env["spent"]["credit"] == []


def test_qc_pass_whose_order_cannot_be_read_says_so(client, env, monkeypatch):
    _seed(env)
    from api.routers.orders import delivery

    monkeypatch.setattr(delivery, "get_order_repository", lambda: None)
    r = client.post("/api/v1/workshop/jobs/J-1/qc?passed=true", headers=_bench())
    assert r.status_code == 200, r.text
    assert "could not be read" in r.json()["order_warning"]
    assert _job(env)["status"] == "READY"
    assert _order(env)["status"] == "CONFIRMED"


def _rx_repo(env):
    """The REAL PrescriptionRepository over the same strict in-memory db (no
    fake: a fake that never raises hides the repo's swallow-to-None read)."""
    from database.repositories.prescription_repository import PrescriptionRepository

    coll = env["db"].get_collection("prescriptions")
    for rid, cust in (("rx-1", "c-1"), ("rx-foreign", "c-OTHER")):
        coll.insert_one({"prescription_id": rid, "customer_id": cust})
    return PrescriptionRepository(coll)


def _frame_rx_order(env, rx_id):
    _seed_jobless(env)
    env["db"].get_collection("orders").update_one(
        {"order_id": "O-1"},
        {"$set": {"items": [{"item_type": "FRAME", "product_id": "p-f", "quantity": 1,
                             "unit_price": 3000.0, "prescription_id": rx_id}],
                  "order_type": "prescription_order"}},
    )


@pytest.mark.parametrize(
    "rx_id, kept",
    [("rx-1", True), ("rx-foreign", False), ("rx-missing", False)],
)
def test_the_safety_net_checks_a_frame_rx_and_drops_a_refused_one(env, monkeypatch, rx_id, kept):
    """The till's later POST /workshop/jobs returns this job before its own Rx
    check, so the safety net checks the frame line's Rx: the order customer's
    own is kept; another customer's or an unknown one never reaches the bench."""
    from api import dependencies
    from api.routers.orders.workshop import ensure_workshop_job

    repo = _rx_repo(env)
    monkeypatch.setattr(dependencies, "get_prescription_repository", lambda: repo)
    _frame_rx_order(env, rx_id)
    job_id = ensure_workshop_job(_order(env), "u-test", env["jobs"], env["orders"])
    assert job_id and _order(env)["workshop_job_id"] == job_id
    assert _job(env, job_id)["prescription_id"] == (rx_id if kept else "")


def test_the_safety_net_keeps_the_rx_when_the_clinical_store_cannot_be_read(env, monkeypatch):
    """A read error is not "not found": the real repo's default read swallows it
    into None, which dropped the customer's own Rx from a paid job for good (the
    till's createJob returns this job early). The Rx stays on the job."""
    from api import dependencies
    from api.routers.orders.workshop import ensure_workshop_job

    repo = _rx_repo(env)

    def _down(*a, **k):
        raise RuntimeError("clinical store unreachable")

    monkeypatch.setattr(repo.collection, "find_one", _down)
    monkeypatch.setattr(dependencies, "get_prescription_repository", lambda: repo)
    _frame_rx_order(env, "rx-1")
    job_id = ensure_workshop_job(_order(env), "u-test", env["jobs"], env["orders"])
    assert job_id and _order(env)["workshop_job_id"] == job_id
    assert _job(env, job_id)["prescription_id"] == "rx-1"


def test_the_till_job_create_keeps_the_rx_when_the_clinical_store_cannot_be_read(client, env, monkeypatch):
    """POST /workshop/jobs shares the same Rx gate: a clinical-store outage
    passes the Rx through (its documented fail-soft), never 422 'not found'
    after the money was taken. A truly absent Rx is still refused."""
    from api import dependencies

    repo = _rx_repo(env)
    monkeypatch.setattr(dependencies, "get_prescription_repository", lambda: repo)
    _seed_jobless(env)
    body = {"order_id": "O-1", "frame_details": {"brand": "B"}, "lens_details": {"type": "SV"},
            "prescription_id": "rx-missing", "expected_date": "2026-12-30"}
    r = client.post("/api/v1/workshop/jobs", headers=_mgr(), json=body)
    assert r.status_code == 422 and "was not found" in r.text, r.text

    def _down(*a, **k):
        raise RuntimeError("clinical store unreachable")

    monkeypatch.setattr(repo.collection, "find_one", _down)
    r = client.post("/api/v1/workshop/jobs", headers=_mgr(), json={**body, "prescription_id": "rx-1"})
    assert r.status_code in (200, 201), r.text
    jobs = env["db"].get_collection("workshop_jobs").find({"order_id": "O-1"})
    assert [j["prescription_id"] for j in jobs] == ["rx-1"]
