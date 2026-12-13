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


def test_my_leaves_healthy_returns_own_history_only(monkeypatch):
    # STORE-B4-01 control: the healthy door still answers the SAME stored
    # history and day counts, and only the caller's rows (self scope).
    from api.routers import hr_self_service as m
    from tests.strict_fakes import StrictCollection

    leaves = StrictCollection("leaves", [
        {"leave_id": "L-A", "employee_id": "u-admin", "leave_type": "casual", "status": "APPROVED",
         "from_date": "2026-03-10", "to_date": "2026-03-11", "reason": "family"},
        {"leave_id": "L-P", "employee_id": "u-admin", "leave_type": "SICK", "status": "PENDING",
         "from_date": "2026-06-01", "to_date": "2026-06-03", "reason": "fever"},
        {"leave_id": "L-OLD", "employee_id": "u-admin", "leave_type": "CASUAL", "status": "APPROVED",
         "from_date": "2025-03-10", "to_date": "2025-03-10", "reason": "last year"},
        {"leave_id": "L-X", "employee_id": "u-other", "leave_type": "CASUAL", "status": "APPROVED",
         "from_date": "2026-03-10", "to_date": "2026-03-20", "reason": "colleague"},
    ])

    class _DB:
        def get_collection(self, name):
            assert name == "leaves"
            return leaves

    monkeypatch.setattr(m, "_get_db", lambda: _DB())
    before = [dict(d) for d in leaves.docs]
    out = asyncio.run(m.my_leaves(year=2026, current_user=ADMIN))
    assert out["year"] == 2026
    assert [(x["leave_id"], x["status"], x["days"]) for x in out["leaves"]] == [
        ("L-P", "PENDING", 3), ("L-A", "APPROVED", 2)]  # newest first; colleague + 2025 absent
    assert out["summary"] == {"approved_days": 2, "pending_days": 3, "by_type": {"CASUAL": 2}}
    assert "colleague" not in str(out)
    assert leaves.docs == before  # a read never mutates

    other = {"user_id": "u-other", "roles": ["SALES_STAFF"], "store_ids": ["S1"], "active_store_id": "S1"}
    out2 = asyncio.run(m.my_leaves(year=2026, current_user=other))
    assert [x["leave_id"] for x in out2["leaves"]] == ["L-X"]
    assert out2["summary"]["approved_days"] == 11 and out2["summary"]["pending_days"] == 0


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


# --- store-credit ledger GET: healthy control + foreign-store boundary --------
# (the 503 tests above only prove the outage path; these prove the reordered
# handler still answers the stored figures and still hides another shop's customer)

def _ledger_fixture(monkeypatch):
    from api.routers import customers as m
    from tests.strict_fakes import StrictCollection

    cust = {"customer_id": "C1", "store_id": "S1", "home_store_id": "S1", "store_credit": 1000.0}

    class _Repo:
        def find_by_id(self, cid):
            return dict(cust) if cid == "C1" else None

    ledger = StrictCollection("credit_note_ledger", [
        {"entry_id": "E1", "customer_id": "C1", "entry_type": "ADJUSTED", "amount": 600.0,
         "balance_after": 600.0, "created_at": "2026-12-01T10:00:00+00:00"},
        {"entry_id": "E2", "customer_id": "C1", "entry_type": "ADJUSTED", "amount": 400.0,
         "balance_after": 1000.0, "created_at": "2026-12-02T10:00:00+00:00"},
        {"entry_id": "X1", "customer_id": "C2", "entry_type": "ADJUSTED", "amount": 50.0,
         "balance_after": 50.0, "created_at": "2026-12-03T10:00:00+00:00"},
    ])
    monkeypatch.setattr(m, "get_customer_repository", lambda: _Repo())
    monkeypatch.setattr(m, "_ledger_coll", lambda: ledger)
    return m, ledger


@pytest.mark.parametrize("user", [
    ADMIN,
    {"user_id": "u-sm", "roles": ["STORE_MANAGER"], "store_ids": ["S1"], "active_store_id": "S1"},
])
def test_store_credit_ledger_healthy_returns_stored_balance_newest_first(monkeypatch, user):
    m, ledger = _ledger_fixture(monkeypatch)
    before = [dict(d) for d in ledger.docs]
    out = asyncio.run(m.get_store_credit_ledger(customer_id="C1", current_user=user))
    assert out["customer_id"] == "C1"
    assert out["balance"] == 1000.0
    assert [e["entry_id"] for e in out["entries"]] == ["E2", "E1"]  # newest first, C2 excluded
    assert all("_id" not in e for e in out["entries"])
    assert ledger.docs == before  # a read never mutates the ledger


def test_store_credit_ledger_foreign_store_is_404_before_any_ledger_read(monkeypatch):
    m, _ = _ledger_fixture(monkeypatch)

    class _NoRead:
        def find(self, *a, **k):
            pytest.fail("ledger read for a foreign-store customer")

    monkeypatch.setattr(m, "_ledger_coll", lambda: _NoRead())
    other = {"user_id": "u-sm2", "roles": ["STORE_MANAGER"], "store_ids": ["S2"], "active_store_id": "S2"}
    with pytest.raises(HTTPException) as e:
        asyncio.run(m.get_store_credit_ledger(customer_id="C1", current_user=other))
    assert e.value.status_code == 404


# --- residual pass: a read error AFTER startup (repo present, query fails) ----
# db.is_connected is only a startup flag, so a real outage/timeout lands on the
# "repo is not None" path. The fail-soft repo helpers turned it into "not found"
# / [] / 0; these doors must answer 503 instead.

class _BrokenCollection:
    """Every read raises, like a Mongo timeout after startup."""

    def __getattr__(self, name):
        def _boom(*a, **k):
            raise RuntimeError("mongo timeout")
        return _boom


def test_get_product_read_error_is_503_not_404(monkeypatch):
    from api.routers import products as m
    from database.repositories.product_repository import ProductRepository

    monkeypatch.setattr(m, "get_product_repository", lambda: ProductRepository(_BrokenCollection()))
    _is_503(m.get_product(product_id="P-A", current_user=ADMIN))


def test_get_product_genuine_missing_stays_404(monkeypatch):
    from api.routers import products as m
    from database.repositories.product_repository import ProductRepository
    from tests.strict_fakes import StrictCollection

    repo = ProductRepository(StrictCollection("products", []))
    monkeypatch.setattr(m, "get_product_repository", lambda: repo)
    with pytest.raises(HTTPException) as e:
        asyncio.run(m.get_product(product_id="P-NOPE", current_user=ADMIN))
    assert e.value.status_code == 404


def test_list_leaves_read_error_is_503_not_empty(monkeypatch):
    from api.routers import hr as m
    from database.repositories.hr_repository import LeaveRepository

    monkeypatch.setattr(m, "get_leave_repository", lambda: LeaveRepository(_BrokenCollection()))
    _is_503(m.list_leaves(employee_id=None, status=None, store_id=None, current_user=ADMIN))


def test_list_leaves_genuine_empty_stays_200(monkeypatch):
    from api.routers import hr as m
    from database.repositories.hr_repository import LeaveRepository
    from tests.strict_fakes import StrictCollection

    repo = LeaveRepository(StrictCollection("leaves", []))
    monkeypatch.setattr(m, "get_leave_repository", lambda: repo)
    out = asyncio.run(m.list_leaves(employee_id=None, status=None, store_id=None, current_user=ADMIN))
    assert out == {"leaves": [], "total": 0}


def _walkouts_list(m):
    return m.list_walkouts(
        current_user=ADMIN, date_from=None, date_to=None, sales_person_id=None,
        primary_walkout_reason=None, result=None, store_id=None, skip=0, limit=50,
    )


def test_list_walkouts_read_error_is_503_not_zero(monkeypatch):
    from api.routers import walkouts as m

    monkeypatch.setattr(m, "_walkout_collection", lambda: _BrokenCollection())
    _is_503(_walkouts_list(m))


def test_list_walkouts_genuine_empty_stays_zero(monkeypatch):
    from api.routers import walkouts as m
    from tests.strict_fakes import StrictCollection

    monkeypatch.setattr(m, "_walkout_collection", lambda: StrictCollection("walkouts", []))
    out = asyncio.run(_walkouts_list(m))
    assert out["items"] == [] and out["total"] == 0


def test_walkout_repo_default_stays_fail_soft_for_dashboards():
    # Dashboards/scorecard keep the historical fail-soft read; only the list
    # screen opts into strict.
    from database.repositories.walkout_repository import WalkoutRepository

    repo = WalkoutRepository(_BrokenCollection())
    assert repo.list_walkouts() == []
    assert repo.count_walkouts() == 0
