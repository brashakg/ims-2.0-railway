"""Dec-05 re-audit lane l6 (STORE-B4-01, HQ-FINAL-HR-01, HQ-UX10, STORE-B11-01,
STORE-B9-01/CAT03): a read whose database is unavailable answers 503, never a
200 that the screen would show as "none" / Rs 0 / a blank product."""

import asyncio

import pytest
from fastapi import HTTPException

ADMIN = {"user_id": "u-admin", "roles": ["ADMIN"], "store_ids": ["S1"], "active_store_id": "S1"}


def _is_503(coro):
    with pytest.raises(HTTPException) as e:
        asyncio.run(coro)
    assert e.value.status_code == 503


def test_my_leaves_db_missing_is_503(monkeypatch):
    from api.routers import hr_self_service as m

    monkeypatch.setattr(m, "_get_db", lambda: None)
    _is_503(m.my_leaves(year=None, current_user=ADMIN))


def test_my_leaves_query_error_is_503(monkeypatch):
    from api.routers import hr_self_service as m

    class _Boom:
        def get_collection(self, _name):
            raise RuntimeError("mongo timeout")

    monkeypatch.setattr(m, "_get_db", lambda: _Boom())
    _is_503(m.my_leaves(year=None, current_user=ADMIN))


def test_list_leaves_repo_missing_is_503(monkeypatch):
    from api.routers import hr as m

    monkeypatch.setattr(m, "get_leave_repository", lambda: None)
    _is_503(m.list_leaves(employee_id=None, status=None, store_id=None, current_user=ADMIN))


def test_list_campaigns_db_missing_is_503(monkeypatch):
    from api.routers import campaigns as m

    monkeypatch.setattr(m, "_marketing_get_db", lambda: None)
    _is_503(m.list_campaigns(store_id=None, status=None, limit=100, current_user=ADMIN))


@pytest.mark.parametrize("repo_missing,coll_missing", [(True, False), (False, True), (True, True)])
def test_store_credit_ledger_db_missing_is_503(monkeypatch, repo_missing, coll_missing):
    from api.routers import customers as m

    sentinel = object()
    monkeypatch.setattr(m, "get_customer_repository", lambda: None if repo_missing else sentinel)
    monkeypatch.setattr(m, "_ledger_coll", lambda: None if coll_missing else sentinel)
    # Never reached: the 503 comes before any read (and before a scope skip).
    monkeypatch.setattr(m, "_scoped_customer_or_404", lambda *a, **k: pytest.fail("read past a missing DB"))
    _is_503(m.get_store_credit_ledger(customer_id="C1", current_user=ADMIN))


def test_get_product_repo_missing_is_503_not_a_stub(monkeypatch):
    from api.routers import products as m

    monkeypatch.setattr(m, "get_product_repository", lambda: None)
    _is_503(m.get_product(product_id="P-A", current_user=ADMIN))
