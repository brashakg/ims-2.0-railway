"""
The IMPORT door (POST /products/import) and its Approve
======================================================
A migration tool (the TechCherry catalogue import) brings products in for a
person to review. Through the REAL router functions over mongomock:

  * an import is born DRAFT, switched off (off the till's active-only search)
    and held (import_pending) -- even when every field is filled
  * its source and reviewer notes live on the product row only: never on the
    catalogue copy (whatever reaches the copy can reach Shopify)
  * the same legacy item is imported once only (409 ALREADY_IMPORTED); the
    door's duplicate rule still names an existing product (409)
  * it waits in Needs review; the website gate holds it; the reorder rule
    reads it as new, not discontinued
  * a plain save can neither switch it on nor clear its hold; the reviewer
    can dismiss notes and put its category right
  * Approve: never by the login that imported it, never while a field other
    than the cost is missing; then it is switched on, the notes are cleared,
    the catalogue copy follows and an audit row is written
  * the rbac rows equal the code gates

Run: JWT_SECRET_KEY=test ENVIRONMENT=test python -m pytest backend/tests/test_product_import_door.py -q
No emoji (Windows cp1252).
"""

from __future__ import annotations

import asyncio

import pytest
from fastapi import HTTPException

from api.routers import catalog as catalog_mod
from api.routers import products
from api.services import product_master as pm
from api.services import rbac_policy
from api.services.reorder_policy import discontinued
from api.services.shopify_push import listing
from test_catalog_flags_archive import ADMIN, CAT_MGR, _user, env  # noqa: F401

BOT = _user("u-import-bot", "CATALOG_MANAGER")


def _body(key="FR-BURBERRY-BE1350-1109-54-METAL", **over):
    body = {
        "category": "FRAME",
        "brand": "Burberry",
        "model": "BE1350",
        "color": "1109",
        "size": "54",
        "mrp": 18990,
        "offer_price": 18990,
        "attributes": {"frame_material": "Metal", "gender": "Women"},
        "import_source": {
            "system": "techcherry",
            "key": key,
            "label": key,
            "group": "BURBERRY FRAME",
            "barcodes": ["2511932"],
            "batch": "pilot-1",
        },
        "review_notes": [
            {"code": "BRAND_TYPO", "message": "Brand spelled BRUBERRY in TechCherry.",
             "severity": "warning", "field": "brand_name", "suggestion": "Burberry"},
        ],
    }
    body.update(over)
    return products.ProductImport(**body)


def do_import(user=BOT, **kw):
    return asyncio.run(products.import_product(_body(**kw), current_user=user))


def approve(pid, user=ADMIN):
    return asyncio.run(products.approve_imported_product(pid, current_user=user))


def edit(pid, user=ADMIN, **patch):
    return asyncio.run(products.update_product(pid, products.ProductUpdate(**patch), current_user=user))


def spine(env, pid):
    return env["db"].products.find_one({"product_id": pid})


def twin(env, pid):
    s = spine(env, pid)
    return env["db"].catalog_products.find_one({"id": s["pim_product_id"]})


# --------------------------------------------------------------------------
# Born held
# --------------------------------------------------------------------------
def test_import_is_born_draft_off_and_held_even_when_complete(env):
    out = do_import()
    s = spine(env, out["product_id"])
    assert out["import_pending"] is True
    assert s["import_pending"] is True
    assert s["is_active"] is False
    # Complete but for the cost, yet DRAFT: a person approves an import.
    assert s["catalog_status"] == "DRAFT" and out["catalog_status"] == "DRAFT"
    assert s["import_key"] == "TECHCHERRY:FR-BURBERRY-BE1350-1109-54-METAL"
    assert s["import_source"]["system"] == "TECHCHERRY"
    assert s["import_source"]["barcodes"] == ["2511932"]
    assert s["review_notes"][0]["code"] == "BRAND_TYPO"
    assert s["imported_by"] == "u-import-bot"
    assert s["imported_at"]


def test_source_and_notes_never_reach_the_catalogue_copy(env):
    out = do_import()
    t = twin(env, out["product_id"])
    assert t is not None
    flat = repr(t)
    for leaked in ("import_source", "review_notes", "import_key", "BRUBERRY", "2511932", "imported_by"):
        assert leaked not in flat, leaked


def test_same_legacy_item_imports_once(env):
    first = do_import()
    with pytest.raises(HTTPException) as exc:
        do_import(color="1326")  # a different product, the same legacy key
    assert exc.value.status_code == 409
    assert exc.value.detail["code"] == "ALREADY_IMPORTED"
    assert exc.value.detail["existing"]["product_id"] == first["product_id"]
    assert env["db"].products.count_documents({"import_pending": True}) == 1


def test_an_existing_product_still_answers_the_duplicate_rule(env):
    do_import()
    with pytest.raises(HTTPException) as exc:
        do_import(key="FR-BURBERRY-BE1350-1109-54-ACETATE")  # same frame, another legacy row
    assert exc.value.status_code == 409
    assert exc.value.detail["code"] == "DUPLICATE_PRODUCT"


def test_cost_is_not_the_import_tools_to_set(env):
    with pytest.raises(HTTPException) as exc:
        do_import(cost_price=5000)
    assert exc.value.status_code == 403
    assert env["db"].products.count_documents({"import_pending": True}) == 0


def test_below_the_draft_floor_is_refused(env):
    with pytest.raises(HTTPException) as exc:
        do_import(model="", attributes={})
    assert exc.value.status_code == 422


# --------------------------------------------------------------------------
# Held: Needs review, website, reorder
# --------------------------------------------------------------------------
def test_waits_in_needs_review(env):
    out = do_import()
    t = dict(twin(env, out["product_id"]))
    pm.stamp_ordered_drafts([t], env["db"].products)
    assert t["import_pending"] is True and t["ordered_draft"] is False
    assert t["spine_product_id"] == out["product_id"]
    assert pm.in_needs_review(t)


def test_website_holds_it(env):
    out = do_import()
    assert listing._not_ready(pm, spine(env, out["product_id"]), None) == (
        "an import waiting for approval in Needs review"
    )


def test_reorder_reads_it_as_new(env):
    out = do_import()
    assert discontinued(spine(env, out["product_id"])) is False


def test_catalogue_review_doors_refuse_it(env):
    out = do_import()
    with pytest.raises(HTTPException) as exc:
        catalog_mod._refuse_ordered_draft(twin(env, out["product_id"]))
    assert exc.value.status_code == 409
    assert "imported" in exc.value.detail


# --------------------------------------------------------------------------
# A plain save
# --------------------------------------------------------------------------
def test_a_save_cannot_switch_it_on(env):
    pid = do_import()["product_id"]
    with pytest.raises(HTTPException) as exc:
        edit(pid, is_active=True)
    assert exc.value.status_code == 409
    s = spine(env, pid)
    assert s["is_active"] is False and s["import_pending"] is True


def test_the_master_update_door_cannot_switch_it_on_either(env, monkeypatch):
    from api import dependencies as deps
    from api.routers import product_master as master_router

    for name in ("get_product_repository", "get_audit_repository", "get_db"):
        monkeypatch.setattr(master_router, name, getattr(deps, name), raising=False)
    pid = do_import()["product_id"]
    with pytest.raises(HTTPException) as exc:
        asyncio.run(master_router.update_master_product(
            pid, master_router.ProductMasterUpdate(is_active=True), current_user=BOT,
        ))
    assert exc.value.status_code == 409
    s = spine(env, pid)
    assert s["is_active"] is False and s["import_pending"] is True


def test_a_complete_save_keeps_it_held(env):
    pid = do_import()["product_id"]
    edit(pid, attributes={"shape": "Pilot"})
    s = spine(env, pid)
    assert s["import_pending"] is True and s["is_active"] is False


def test_reviewer_dismisses_notes_and_corrects_category(env):
    pid = do_import()["product_id"]
    edit(pid, review_notes=[])
    assert spine(env, pid)["review_notes"] == []
    edit(pid, category="SG")
    s = spine(env, pid)
    assert s["category"] == "SUNGLASS"
    assert s["import_pending"] is True


# --------------------------------------------------------------------------
# Approve
# --------------------------------------------------------------------------
def test_the_importing_login_cannot_approve_its_own_import(env):
    pid = do_import()["product_id"]
    with pytest.raises(HTTPException) as exc:
        approve(pid, user=BOT)
    assert exc.value.status_code == 403
    assert spine(env, pid)["import_pending"] is True


def test_approve_refused_while_a_field_is_missing(env):
    pid = do_import(color=None, key="FR-BURBERRY-BE1350-NOCOL")["product_id"]
    with pytest.raises(HTTPException) as exc:
        approve(pid)
    assert exc.value.status_code == 422
    assert "colour" in str(exc.value.detail).lower()
    assert spine(env, pid)["is_active"] is False


def test_approve_switches_it_on_and_records_who(env):
    pid = do_import()["product_id"]
    out = approve(pid, user=CAT_MGR)
    s = spine(env, pid)
    assert out["is_active"] is True
    assert s["is_active"] is True and s["import_pending"] is False
    assert s["review_notes"] == []
    assert s["import_approved_by"] == CAT_MGR["user_id"]
    assert s["import_approved_at"]
    # Complete but for the cost: DRAFT naming only the cost, as any product.
    assert s["catalog_status"] == "DRAFT" and s["done_gaps"] == ["cost_price"]
    # Where it came from stays on record.
    assert s["import_source"]["key"] == "FR-BURBERRY-BE1350-1109-54-METAL"
    assert twin(env, pid)["is_active"] is True
    assert env["db"].audit_logs.count_documents(
        {"action": "product.import_approved", "entity_id": pid}
    ) == 1
    # Off hold: the queue, the website gate and the reorder rule let it go.
    t = dict(twin(env, pid))
    pm.stamp_ordered_drafts([t], env["db"].products)
    assert not pm.in_needs_review(t)
    assert listing._not_ready(pm, s, None) != "an import waiting for approval in Needs review"


def test_approve_twice_is_refused(env):
    pid = do_import()["product_id"]
    approve(pid)
    with pytest.raises(HTTPException) as exc:
        approve(pid)
    assert exc.value.status_code == 409


def test_a_product_never_imported_cannot_be_approved(env):
    with pytest.raises(HTTPException) as exc:
        approve("P1")
    assert exc.value.status_code == 409


def test_a_deleted_import_leaves_the_hold():
    held = {"import_pending": True, "is_active": False}
    assert pm.is_import_pending(held)
    assert not pm.is_import_pending({**held, "deleted_at": "2026-12-16T10:00:00"})


# --------------------------------------------------------------------------
# RBAC rows equal the code gates
# --------------------------------------------------------------------------
@pytest.mark.parametrize("path", [
    "/api/v1/products/import",
    "/api/v1/products/{product_id}/approve-import",
])
def test_policy_rows_match_the_catalogue_write_roles(path):
    row = next(r for r in rbac_policy.POLICY if r["method"] == "POST" and r["path"] == path)
    assert sorted(row["allowed"]) == sorted(products._CATALOG_ROLES)
