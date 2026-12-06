"""UXP-10: a finished count carries the none-found coverage floor the reconcile
door enforces, so the screen can explain it before the button (read-only)."""

import asyncio

import mongomock

from api.routers.inventory import stock_count_reconcile as scr
from api.services import policy_engine


def _get(monkeypatch, floor):
    db = mongomock.MongoClient()["ims_floor_readback"]
    db["stock_counts"].insert_one({
        "count_id": "C1", "store_id": "S1", "status": "completed",
        "coverage_percentage": 50.0, "products_counted": 5, "products_expected": 10,
    })
    monkeypatch.setattr(scr, "_get_db", lambda: db)
    real = policy_engine.get_policy
    monkeypatch.setattr(
        policy_engine, "get_policy",
        lambda key, scope=None, **kw: floor if key == scr.NONE_FOUND_COVERAGE_KEY else real(key, scope, **kw),
    )
    user = {"user_id": "a1", "roles": ["ADMIN"], "store_ids": ["S1"], "active_store_id": "S1"}
    return asyncio.run(scr.get_stock_count("C1", current_user=user))


def test_the_count_says_the_floor_the_write_off_door_uses(monkeypatch):
    assert _get(monkeypatch, 90.0)["none_found_min_coverage_pct"] == 90.0
    assert _get(monkeypatch, 75.0)["none_found_min_coverage_pct"] == 75.0
