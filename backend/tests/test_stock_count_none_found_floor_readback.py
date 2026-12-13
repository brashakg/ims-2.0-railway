"""UXP-10: a finished count carries the none-found coverage floor the reconcile
door enforces, so the screen can explain it before the button (read-only).
The GET and the write-off door read the SAME policy value; the store manager
(who sends the request) reads it too."""

import asyncio

import mongomock
import pytest
from fastapi import HTTPException

from api.routers.inventory import stock_count_reconcile as scr
from api.services import policy_engine

ADMIN = {"user_id": "a1", "roles": ["ADMIN"], "store_ids": ["S1"], "active_store_id": "S1"}
MANAGER = {"user_id": "m1", "roles": ["STORE_MANAGER"], "store_ids": ["S1"], "active_store_id": "S1"}


def _patch_floor(monkeypatch, floor):
    real = policy_engine.get_policy
    monkeypatch.setattr(
        policy_engine, "get_policy",
        lambda key, scope=None, **kw: floor if key == scr.NONE_FOUND_COVERAGE_KEY else real(key, scope, **kw),
    )


def _get(monkeypatch, floor, user=ADMIN, coverage=50.0):
    db = mongomock.MongoClient()["ims_floor_readback"]
    db["stock_counts"].insert_one({
        "count_id": "C1", "store_id": "S1", "status": "completed",
        "coverage_percentage": coverage, "products_counted": 5, "products_expected": 10,
    })
    monkeypatch.setattr(scr, "_get_db", lambda: db)
    _patch_floor(monkeypatch, floor)
    return asyncio.run(scr.get_stock_count("C1", current_user=user))


def test_the_count_says_the_floor_the_write_off_door_uses(monkeypatch):
    assert _get(monkeypatch, 90.0)["none_found_min_coverage_pct"] == 90.0
    assert _get(monkeypatch, 75.0)["none_found_min_coverage_pct"] == 75.0


def test_the_store_manager_who_sends_the_request_reads_the_floor_too(monkeypatch):
    # mask_cost strips cost fields for a manager, never the floor.
    assert _get(monkeypatch, 90.0, user=MANAGER)["none_found_min_coverage_pct"] == 90.0
    assert _get(monkeypatch, 75.0, user=MANAGER)["none_found_min_coverage_pct"] == 75.0


@pytest.mark.parametrize("floor, refused", [(90.0, True), (75.0, False)])
def test_the_write_off_door_refuses_by_the_same_value_the_get_shows(monkeypatch, floor, refused):
    doc = _get(monkeypatch, floor, coverage=80.0)
    shown = doc["none_found_min_coverage_pct"]
    assert shown == floor
    if refused:
        with pytest.raises(HTTPException) as exc:
            scr._refuse_none_found_below_coverage(doc)
        assert exc.value.status_code == 400 and f"at least {shown:g}%" in exc.value.detail
    else:
        scr._refuse_none_found_below_coverage(doc)  # 80% >= 75%: allowed
