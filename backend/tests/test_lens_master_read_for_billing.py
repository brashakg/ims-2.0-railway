"""DEC05-SALES-01: the Billing +Lens wizard must be able to READ the lens
masters (brands / indices / coatings / add-ons) for every role that may ring a
sale, while every master WRITE stays Admin-only.

Before the fix the wizard read /api/v1/admin/lens/*, a router gated
ADMIN/SUPERADMIN, so an ordinary SALES_STAFF got 403 on all four and the wizard
said "No lens configuration found" even when an Admin had configured it.
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

MASTERS = {
    "brands": ("lens_brand_masters", {"brand_id": "LB-1", "name": "Synth Lens", "code": "SYN"}),
    "indices": ("lens_index_masters", {"index_id": "LI-1", "value": "1.56", "multiplier": 1.0}),
    "coatings": ("lens_coating_masters", {"coating_id": "LC-1", "name": "AR", "code": "AR", "price": 400}),
    "addons": ("lens_addon_masters", {"addon_id": "LA-1", "name": "Tint", "code": "TINT", "price": 200}),
}


def _token(role: str) -> str:
    from api.routers.auth import create_access_token

    return create_access_token({
        "user_id": f"t-{role.lower()}", "username": role.lower(),
        "roles": [role], "active_role": role,
        "store_ids": ["S1"], "active_store_id": "S1",
    })


@pytest.fixture
def masters(monkeypatch):
    from api.routers import admin_catalog as mod

    class _Coll:
        def __init__(self, docs):
            self.docs = docs

        def find(self, *_a, **_k):
            return self

        def sort(self, *_a, **_k):
            return iter([dict(d) for d in self.docs])

        def find_one(self, *_a, **_k):
            return None

    by_coll = {coll: _Coll([doc]) for coll, doc in MASTERS.values()}
    monkeypatch.setattr(mod, "_coll", lambda name: by_coll.get(name))
    return by_coll


@pytest.mark.parametrize("role", ["SALES_STAFF", "SALES_CASHIER", "CASHIER", "STORE_MANAGER", "ADMIN"])
@pytest.mark.parametrize("kind", list(MASTERS))
def test_billing_roles_read_lens_masters(client, masters, role, kind):
    r = client.get(f"/api/v1/lens-masters/{kind}", headers={"Authorization": f"Bearer {_token(role)}"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["total"] == 1
    assert body[kind][0] == MASTERS[kind][1]


@pytest.mark.parametrize("role", ["OPTOMETRIST", "WORKSHOP_STAFF", "ACCOUNTANT", "INVESTOR"])
def test_non_billing_roles_cannot_read(client, masters, role):
    r = client.get("/api/v1/lens-masters/brands", headers={"Authorization": f"Bearer {_token(role)}"})
    assert r.status_code == 403


@pytest.mark.parametrize(
    "method,path,body",
    [
        ("post", "/api/v1/admin/lens/brands", {"name": "X", "code": "X"}),
        ("put", "/api/v1/admin/lens/brands/LB-1", {"name": "Y"}),
        ("delete", "/api/v1/admin/lens/brands/LB-1", None),
        ("post", "/api/v1/admin/lens/indices", {"value": "1.67", "multiplier": 1.2}),
        ("post", "/api/v1/admin/lens/coatings", {"name": "X", "code": "X", "price": 1}),
        ("post", "/api/v1/admin/lens/addons", {"name": "X", "code": "X", "price": 1, "type": "ADDON"}),
        ("get", "/api/v1/admin/lens/pricing-ranges", None),
    ],
)
def test_sales_staff_master_writes_stay_admin_only(client, masters, method, path, body):
    kw = {"headers": {"Authorization": f"Bearer {_token('SALES_STAFF')}"}}
    if body is not None:
        kw["json"] = body
    r = getattr(client, method)(path, **kw)
    assert r.status_code == 403, (path, r.status_code, r.text)


def test_policy_rows_mirror_sale_roles():
    """The RBAC registry row for the new read must be exactly the sale roles,
    so the capability union cannot widen anything else."""
    from api.routers.orders._shared import SALE_ROLES
    from api.services import rbac_policy

    for kind in MASTERS:
        row = rbac_policy.policy_for("GET", f"/api/v1/lens-masters/{kind}")
        assert row is not None and sorted(row["allowed"]) == sorted(SALE_ROLES)
        assert rbac_policy.policy_for("POST", f"/api/v1/lens-masters/{kind}") is None


@pytest.mark.parametrize("kind", list(MASTERS))
@pytest.mark.parametrize("failure", ["db_offline", "query_raises"])
def test_outage_is_503_not_an_empty_setup(client, monkeypatch, kind, failure):
    """A DB outage must not reach the +Lens wizard as 200 [] ("nothing set
    up, ask your Admin"): it is a 503, which the wizard shows as unavailable."""
    from api.routers import admin_catalog as mod

    class _Broken:
        def find(self, *_a, **_k):
            raise RuntimeError("mongo down")

    monkeypatch.setattr(mod, "_coll", lambda name: None if failure == "db_offline" else _Broken())
    r = client.get(f"/api/v1/lens-masters/{kind}", headers={"Authorization": f"Bearer {_token('SALES_STAFF')}"})
    assert r.status_code == 503, r.text


def test_genuinely_empty_master_is_still_200(client, monkeypatch):
    from api.routers import admin_catalog as mod

    class _Empty:
        def find(self, *_a, **_k):
            return self

        def sort(self, *_a, **_k):
            return iter([])

    monkeypatch.setattr(mod, "_coll", lambda name: _Empty())
    r = client.get("/api/v1/lens-masters/brands", headers={"Authorization": f"Bearer {_token('SALES_STAFF')}"})
    assert r.status_code == 200 and r.json() == {"brands": [], "total": 0}
