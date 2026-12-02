"""F-1444-A round 4, on a REAL Mongo (native PyMongo): a stale raiser never
stamps a NEWER total-mismatch episode as alerted.

Raiser A works from an OLD read of the order (episode E1, Rs 600 vs 1098) and
creates the E1 task. Before A stamps, webhook W2 lands an edit: the check
moves to episode E2 (Rs 650) and W2's own raise fails (the task store threw).
Then A stamps. Unguarded, A's stamp marked E2 alerted with no E2 task -- a
lost alert. The stamp is conditional on the episode A handled, so E2 stays
unstamped and the next sweep raises it. Decision D149: while E1's task is
still OPEN it covers E2 (stamped, no second task).

Runs against IMS_NATIVE_MONGO_URL (else MONGODB_URL, else localhost:27017) in
a throwaway ims_claude_r6_9014_* database, dropped after the test."""
from __future__ import annotations

import os
import sys
import uuid

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

URL = os.getenv("IMS_NATIVE_MONGO_URL") or os.getenv("MONGODB_URL") or "mongodb://localhost:27017"
OID = "ORD-TMM-STALE-1"


@pytest.fixture
def native(monkeypatch):
    from pymongo import MongoClient

    client = MongoClient(URL, serverSelectionTimeoutMS=3000)
    name = f"ims_claude_r6_9014_{uuid.uuid4().hex[:8]}"
    db = client[name]
    assert db.name == name and name.startswith("ims_claude_")
    from api.services import task_triggers

    monkeypatch.setattr(task_triggers, "_person_holding", lambda *a, **k: None)
    yield db
    assert db.name == name
    client.drop_database(name)


def _tasks(db):
    return sorted(t["_id"] for t in db.tasks.find({"source_ref": f"online_total_mismatch:{OID}"}))


@pytest.mark.parametrize("e1_closed_before_sweep", [True, False])
def test_stale_raiser_never_stamps_a_newer_episode(native, monkeypatch, e1_closed_before_sweep):
    import api.dependencies as deps
    from api.services import shopify_ingest, task_triggers
    from api.services.online_order_mapper import _edit_recheck
    from database.repositories.task_repository import TaskRepository

    db = native
    repo = TaskRepository(db.tasks)
    state = {"repo_down": False}

    def get_repo():
        if state["repo_down"]:
            raise RuntimeError("task store down")
        return repo

    monkeypatch.setattr(deps, "get_task_repository", get_repo)

    e1 = {"status": "MISMATCH", "shopify_total": 600.0, "ims_total": 1098.0,
          "difference": -498.0, "shopify_discounts": 0.0, "shopify_shipping": 0.0,
          "shopify_tax": 0.0, "episode": 1}
    db.orders.insert_one({"_id": OID, "order_id": OID, "order_number": "BV-STALE-1",
                          "status": "CONFIRMED", "grand_total": 1098.0,
                          "store_id": "BV-ONLINE-01", "shopify_totals_check": e1})
    stale_read = db.orders.find_one({"order_id": OID})  # raiser A's read: E1

    real_worklist = task_triggers.task_on_worklist
    fired = {"w2": False}

    def w2_lands_between_create_and_stamp(*a, **k):
        if not fired["w2"]:
            fired["w2"] = True
            # W2: an edit to Rs 650; apply_fact stores the new check ...
            now = db.orders.find_one({"order_id": OID})
            e2 = _edit_recheck(now, {"current_total_price": "650.00"}, None)
            assert e2["episode"] == 2 and e2["status"] == "MISMATCH"
            db.orders.update_one({"order_id": OID}, {"$set": {"shopify_totals_check": e2}})
            # ... and its own raise fails (the task store threw).
            state["repo_down"] = True
            shopify_ingest._raise_total_mismatch_task(db, {**now, "shopify_totals_check": e2})
            state["repo_down"] = False
        return real_worklist(*a, **k)

    monkeypatch.setattr(task_triggers, "task_on_worklist", w2_lands_between_create_and_stamp)
    shopify_ingest._raise_total_mismatch_task(db, stale_read)  # A: creates E1, then stamps
    monkeypatch.setattr(task_triggers, "task_on_worklist", real_worklist)
    assert fired["w2"]

    e1_id = f"TSK-TMM-{OID}-E1-60000-109800"
    assert _tasks(db) == [e1_id]
    after = db.orders.find_one({"order_id": OID})["shopify_totals_check"]
    assert after["episode"] == 2 and after["shopify_total"] == 650.0
    # THE defect: A's stale stamp must not mark E2 alerted.
    assert not after.get("task_raised")

    if e1_closed_before_sweep:  # an admin closed the E1 task meanwhile
        db.tasks.update_one({"_id": e1_id}, {"$set": {"status": "COMPLETED"}})

    # The next sweep re-reads the order and raises E2's own task (or, while
    # E1's task is still open, D149: E1 covers it).
    shopify_ingest._raise_total_mismatch_task(db, db.orders.find_one({"order_id": OID}))
    e2_id = f"TSK-TMM-{OID}-E2-65000-109800"
    assert _tasks(db) == ([e1_id, e2_id] if e1_closed_before_sweep else [e1_id])
    assert db.orders.find_one({"order_id": OID})["shopify_totals_check"]["task_raised"] is True


def test_the_raiser_of_the_current_episode_still_stamps(native, monkeypatch):
    """The guard matches the booking's episode-0 check (no `episode` key)."""
    import api.dependencies as deps
    from api.services import shopify_ingest
    from database.repositories.task_repository import TaskRepository

    db = native
    monkeypatch.setattr(deps, "get_task_repository", lambda: TaskRepository(db.tasks))
    check = {"status": "MISMATCH", "shopify_total": 950.0, "ims_total": 999.0,
             "difference": -49.0, "shopify_discounts": 0.0, "shopify_shipping": 0.0,
             "shopify_tax": 0.0}
    db.orders.insert_one({"_id": OID, "order_id": OID, "status": "CONFIRMED",
                          "grand_total": 999.0, "shopify_totals_check": check})
    shopify_ingest._raise_total_mismatch_task(db, db.orders.find_one({"order_id": OID}))
    assert _tasks(db) == [f"TSK-TMM-{OID}-E0-95000-99900"]
    assert db.orders.find_one({"order_id": OID})["shopify_totals_check"]["task_raised"] is True
