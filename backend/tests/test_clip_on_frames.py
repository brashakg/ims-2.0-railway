"""
Clip-on frames (D156, owner 2026-12-03): the clip fields, the 18% boxed-set
GST rule, loose clips, the variant copy rule and the website tags / title /
collection / description.

  * FRAME carries clip_on (blank | Clip(s) in box | Clip-ready, no clip in box)
    and clip_1..clip_3 from ONE fixed list, the same on the form
    (categoryFields.ts) and on the server (product_master).
  * A boxed set needs Clip 1; clips only on a boxed set; Clip 2 after Clip 1,
    Clip 3 after Clip 2 -- refused at the door (422).
  * A boxed set (and a loose Clip-On accessory) is HSN 900410 / 18% whatever
    was typed, at create AND on edit; un-setting it restores the frame's HSN.
    Ordinary and clip-ready frames are untouched.

Run: JWT_SECRET_KEY=test ENVIRONMENT=test python -m pytest backend/tests/test_clip_on_frames.py -q
"""

# pylint: disable=protected-access

from __future__ import annotations

import asyncio
import os
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("JWT_SECRET_KEY", "test")
os.environ.setdefault("ENVIRONMENT", "test")

from api.services import product_master as pm  # noqa: E402
from api.services import gst_rates  # noqa: E402
from api.services import shopify_tag_gen as tg  # noqa: E402
from api.services.product_description import (  # noqa: E402
    build_model_description_html,
    build_shopify_description_html,
)
from api.services.product_naming import build_model_handle, build_model_title  # noqa: E402
from api.services.shopify_push import collection_registry as reg  # noqa: E402

IN_BOX = "Clip(s) in box"
READY = "Clip-ready, no clip in box"

_FE = (
    Path(__file__).resolve().parents[2]
    / "frontend" / "src" / "domain" / "catalog" / "productAdd"
)


def _frame(**attrs):
    base = {"brand_name": "Polaroid", "model_no": "PLD 6134/CS", "colour_code": "J5G/UC"}
    base.update(attrs)
    return base


def _create(attrs, category="FRAME", **over):
    kw = dict(
        db=None, category=category, attributes=attrs, mrp=5000, offer_price=5000,
        sku="FRCLIPTEST1", discount_category="PREMIUM",
    )
    kw.update(over)
    return pm.normalise_payload(**kw)


# ---------------------------------------------------------------------------
# 1. One registry, two copies: the form and the server agree
# ---------------------------------------------------------------------------


def _ts_list(src, name):
    body = re.search(rf"export const {name} = \[(.*?)\];", src, re.S).group(1)
    return re.findall(r"'([^']*)'", body)


@pytest.mark.skipif(not _FE.exists(), reason="frontend not checked out")
def test_the_form_and_the_server_carry_the_same_clip_fields_and_lists():
    src = (_FE / "categoryFields.ts").read_text(encoding="utf-8")
    assert _ts_list(src, "CLIP_ON_OPTIONS") == list(pm.CLIP_ON_VALUES)
    assert _ts_list(src, "CLIP_OPTIONS") == list(pm.CLIP_VALUES)
    fr = src[src.index("\n  FR: [") : src.index("\n  ],", src.index("\n  FR: ["))]
    for name, opts in (("clip_on", "CLIP_ON_OPTIONS"), ("clip_1", "CLIP_OPTIONS"),
                       ("clip_2", "CLIP_OPTIONS"), ("clip_3", "CLIP_OPTIONS")):
        assert re.search(rf"name: '{name}', label: '{re.escape(pm.field_label(name))}', "
                         rf"type: 'select', required: false, options: {opts} ", fr), name
        assert name in pm.optional_fields("FRAME")
    acc = src[src.index("\n  ACC: [") : src.index("\n  ],", src.index("\n  ACC: ["))]
    assert f"'{gst_rates.ACCESSORY_CLIP_ON}'" in acc
    assert f"CLIP_ON_IN_BOX = '{gst_rates.CLIP_ON_IN_BOX}'" in src
    form = (_FE / "formModel.ts").read_text(encoding="utf-8")
    assert f"CLIP_ON_HSN = '{gst_rates.CLIP_ON_HSN}'" in form


def test_the_list_is_exactly_the_owner_approved_one():
    assert pm.CLIP_ON_VALUES == (IN_BOX, READY)
    assert pm.CLIP_VALUES == (
        "Grey polarised", "Green polarised", "Brown polarised", "Blue polarised",
        "Grey/purple polarised", "Yellow night-drive", "Grey (non-polarised)",
        "Brown (non-polarised)", "Mirror (polarised)", "Mirror (non-polarised)",
        "Clear", "Blue-cut clear", "Empty clip (no lenses)",
    )


# ---------------------------------------------------------------------------
# 2. The door refuses a set that does not add up
# ---------------------------------------------------------------------------


def test_a_boxed_set_without_clip_1_is_refused_at_create():
    with pytest.raises(pm.ProductMasterError) as e:
        _create(_frame(clip_on=IN_BOX))
    assert e.value.status == 422 and e.value.field == "clip_1"


def test_a_draft_boxed_set_without_clip_1_names_the_gap():
    doc = _create(_frame(clip_on=IN_BOX), as_draft=True)
    assert "clip_1" in doc["done_gaps"]


@pytest.mark.parametrize(
    "attrs,field",
    [
        (dict(clip_1="Clear"), "clip_1"),  # clips on an ordinary frame
        (dict(clip_on=READY, clip_1="Clear"), "clip_1"),  # clips on a clip-ready frame
        (dict(clip_on=IN_BOX, clip_1="Clear", clip_3="Clear"), "clip_3"),  # 3 before 2
        (dict(clip_on=IN_BOX, clip_2="Clear"), "clip_1"),  # 2 without 1: 1 is missing
        (dict(clip_on=IN_BOX, clip_1="Purple sparkle"), "clip_1"),  # off the list
        (dict(clip_on="Yes"), "clip_on"),  # off the list
    ],
)
def test_the_clip_rules_are_refused_with_the_field_named(attrs, field):
    with pytest.raises(pm.ProductMasterError) as e:
        _create(_frame(**attrs))
    assert e.value.status == 422 and e.value.field == field


def test_clip_2_without_clip_1_is_refused_even_on_a_draft():
    with pytest.raises(pm.ProductMasterError) as e:
        _create(_frame(clip_on=IN_BOX, clip_2="Clear"), as_draft=True)
    assert e.value.field == "clip_2"


def test_a_value_in_any_case_is_stored_in_the_lists_spelling():
    doc = _create(_frame(clip_on="clip(s) IN box", clip_1="grey POLARISED", clip_2="clear"))
    a = doc["attributes"]
    assert (a["clip_on"], a["clip_1"], a["clip_2"]) == (IN_BOX, "Grey polarised", "Clear")


def test_the_clip_fields_are_ignored_off_frames():
    """Only a FRAME has them (a sunglass is 18% anyway)."""
    doc = _create(_frame(clip_on="whatever"), category="SUNGLASS")
    assert doc["hsn_code"] == "900410"


# ---------------------------------------------------------------------------
# 3. GST: 900410 / 18% for a boxed set, nothing else moves
# ---------------------------------------------------------------------------


def test_a_boxed_set_is_900410_at_18_whatever_was_typed():
    doc = _create(_frame(clip_on=IN_BOX, clip_1="Clear"), hsn_code="900311", gst_rate=5.0)
    assert (doc["hsn_code"], doc["gst_rate"]) == ("900410", 18.0)


def test_a_loose_clip_accessory_is_900410_at_18():
    doc = _create({"brand_name": "Generic", "model_name": "Clip 7A 110/CS 54 Grey polarised",
                   "accessory_type": "Clip-On"}, category="ACCESSORIES")
    assert (doc["hsn_code"], doc["gst_rate"]) == ("900410", 18.0)
    other = _create({"brand_name": "Generic", "model_name": "Case", "accessory_type": "Case"},
                    category="ACCESSORIES")
    assert (other["hsn_code"], other["gst_rate"]) == ("392690", 18.0)


@pytest.mark.parametrize("typed", [None, "900319"])
def test_ordinary_and_clip_ready_frames_keep_main_s_hsn_rate_and_name(typed):
    plain = _create(_frame(), hsn_code=typed)
    ready = _create(_frame(clip_on=READY), hsn_code=typed)
    assert (ready["hsn_code"], ready["gst_rate"]) == (plain["hsn_code"], plain["gst_rate"])
    assert plain["hsn_code"] == (typed or "900311") and plain["gst_rate"] == 5.0
    assert ready["name"] == plain["name"]


def test_the_catalogue_twin_takes_the_forced_hsn_too():
    from api.routers import catalog

    class _P:  # just enough ProductCreateInput for the pricing guard
        attributes = _frame(clip_on=IN_BOX, clip_1="Clear")
        hsn_code, gst_rate = "900311", 5.0
        category = catalog.ProductCategory.FRAME

        class pricing:  # noqa: N801
            mrp, offer_price, discount_category = 5000, 5000, None

    assert catalog._guard_catalog_pricing(_P()) == (18.0, "900410")
    _P.attributes = _frame(clip_on=READY)
    assert catalog._guard_catalog_pricing(_P()) == (5.0, "900311")


def test_the_gst_audit_expects_the_forced_hsn():
    assert gst_rates.forced_hsn("FRAME", _frame(clip_on=IN_BOX)) == "900410"
    assert gst_rates.forced_hsn("FR", _frame(clip_on=READY)) is None
    assert gst_rates.forced_hsn("FRAME", _frame()) is None


class _FakeRepo:
    """Just enough ProductRepository for PUT /products/{id}."""

    def __init__(self, doc):
        self.docs = {doc["product_id"]: dict(doc)}

    def find_by_id(self, pid):
        d = self.docs.get(pid)
        return dict(d) if d else None

    def update(self, pid, data):
        self.docs[pid].update(data)
        return True

    def find_by_barcode(self, barcode, exclude_product_id=None, **_kw):
        return None

    def find_many(self, *a, **k):
        return []


def _put(monkeypatch, stored_attrs, **update):
    from api.routers import products as products_mod

    repo = _FakeRepo({
        "product_id": "pid-1", "sku": "FR-1", "category": "FRAME",
        "hsn_code": "900311", "gst_rate": 5.0, "mrp": 5000.0, "offer_price": 5000.0,
        "attributes": dict(stored_attrs),
    })
    monkeypatch.setattr(products_mod, "get_product_repository", lambda: repo)
    monkeypatch.setattr(products_mod._pm, "apply_restamp_atomic", lambda *a, **k: {})
    monkeypatch.setattr(products_mod._pm, "merge_attributes_edit",
                        lambda stored, patch, *a, **k: ({**(stored or {}), **patch}, False))
    asyncio.run(products_mod.update_product(
        "pid-1", products_mod.ProductUpdate(**update),
        current_user={"user_id": "u-1", "username": "editor", "roles": ["ADMIN"]},
    ))
    return repo.docs["pid-1"]


def test_marking_a_frame_a_boxed_set_on_edit_moves_it_to_18(monkeypatch):
    doc = _put(monkeypatch, _frame(), hsn_code="900311",
               attributes={"clip_on": IN_BOX, "clip_1": "Grey polarised"})
    assert (doc["hsn_code"], doc["gst_rate"]) == ("900410", 18.0)


def test_un_setting_it_on_edit_restores_the_frame_hsn(monkeypatch):
    stored = _frame(clip_on=IN_BOX, clip_1="Clear")
    # The form re-sends the whole bag, the stored 900410 included.
    doc = _put(monkeypatch, stored, hsn_code="900410",
               attributes={**stored, "clip_on": READY, "clip_1": ""})
    assert (doc["hsn_code"], doc["gst_rate"]) == ("900311", 5.0)


def test_un_setting_it_with_a_typed_hsn_keeps_what_staff_typed(monkeypatch):
    stored = _frame(clip_on=IN_BOX, clip_1="Clear")
    doc = _put(monkeypatch, stored, hsn_code="900319",
               attributes={**stored, "clip_on": READY, "clip_1": ""})
    assert (doc["hsn_code"], doc["gst_rate"]) == ("900319", 5.0)


def test_an_edit_of_a_boxed_set_must_keep_clip_1(monkeypatch):
    with pytest.raises(Exception) as e:
        _put(monkeypatch, _frame(), attributes={"clip_on": IN_BOX})
    assert getattr(e.value, "status_code", None) == 422


def test_an_ordinary_frame_edit_keeps_the_typed_hsn(monkeypatch):
    doc = _put(monkeypatch, _frame(), hsn_code="900319", attributes={"shape": "Round"})
    assert (doc["hsn_code"], doc["gst_rate"]) == ("900319", 5.0)


def test_the_service_update_door_applies_the_rule_too():
    repo = _FakeRepo({
        "product_id": "pid-2", "sku": "FR-2", "category": "FRAME",
        "hsn_code": "900311", "gst_rate": 5.0, "mrp": 5000.0, "offer_price": 5000.0,
        "attributes": _frame(),
    })
    pm.update_product(product_id="pid-2", patch={"attributes": {"clip_on": IN_BOX, "clip_1": "clear"}},
                      actor="u-1", actor_name="editor", product_repo=repo)
    doc = repo.docs["pid-2"]
    assert (doc["hsn_code"], doc["gst_rate"]) == ("900410", 18.0)
    assert doc["attributes"]["clip_1"] == "Clear"


# ---------------------------------------------------------------------------
# 4. A variant copies clip_on, never the clip colours
# ---------------------------------------------------------------------------


def test_clone_and_vary_keeps_clip_on_and_drops_the_clip_colours(monkeypatch):
    src = {"product_id": "src", "sku": "FR-SRC", "category": "FRAME", "mrp": 5000.0,
           "offer_price": 5000.0, "attributes": _frame(clip_on=IN_BOX, clip_1="Clear", clip_2="Grey polarised")}
    seen = {}

    def _door(payload, **_kw):
        seen.update(payload["attributes"])
        return {"product_id": "new", "sku": "FR-NEW"}

    monkeypatch.setattr(pm, "get_product", lambda *_a, **_k: src)
    monkeypatch.setattr(pm, "create_via_door", _door)
    pm.clone_and_vary(source_id="src", variations=[{"colour_code": "807"}], actor="u", product_repo=object())
    assert seen["clip_on"] == IN_BOX
    assert not {"clip_1", "clip_2", "clip_3"} & set(seen)


# ---------------------------------------------------------------------------
# 5. Website: tags, collection, title, description
# ---------------------------------------------------------------------------


def test_a_boxed_set_is_tagged_clipon_yes_and_one_tag_per_clip():
    tags = tg.generate_attribute_tags(
        "FRAME", _frame(clip_on=IN_BOX, clip_1="Grey/purple polarised",
                        clip_2="Empty clip (no lenses)", clip_3="Grey/purple polarised"))
    assert "clipon_yes" in tags
    assert [t for t in tags if t.startswith("clip_")] == ["clip_grey-purple-polarised", "clip_empty-clip-no-lenses"]


@pytest.mark.parametrize("category,attrs", [
    ("FRAME", _frame()),
    ("FRAME", _frame(clip_on=READY)),
    ("READING_GLASSES", _frame(clip_on=IN_BOX, clip_1="Clear")),  # never on readers
])
def test_ordinary_clip_ready_and_readers_tag_exactly_as_main(category, attrs):
    tags = tg.generate_attribute_tags(category, attrs)
    assert tags == tg.generate_attribute_tags(category, _frame())
    assert not [t for t in tags if t.startswith("clip")]


def test_a_listing_is_clip_on_when_any_colour_is_and_polarized_is_unchanged():
    # Plan D156 s5: a frame-only colour sharing a clip-on model's listing keeps
    # the whole listing in 'Clip-On Eyeglasses' (union); polarized stays all-colours.
    boxed = ["brand_polaroid", "clipon_yes", "clip_clear", "polarization_yes"]
    ready = ["brand_polaroid", "polarization_yes"]
    assert "clipon_yes" in tg.listing_tags([boxed, boxed])
    mixed = tg.listing_tags([boxed, ready])
    assert "clipon_yes" in mixed and "clip_clear" in mixed and "polarization_yes" in mixed
    assert "clipon_yes" in tg.listing_tags([ready, boxed])
    assert "clipon_yes" not in tg.listing_tags([ready, ready])
    assert "polarization_yes" not in tg.listing_tags([boxed, ["brand_polaroid"]])


def test_the_clip_on_eyeglasses_collection_and_polarized_unchanged():
    facts = [
        {"type": "Spectacles", "prices": [5000.0], "brand": "Polaroid",
         "tags": {"brand_polaroid", "clipon_yes"}},
        {"type": "Sunglass", "prices": [2500.0], "brand": "Carrera",
         "tags": {"brand_carrera", "polarization_yes"}},
    ]
    by = {d["handle"]: d for d in reg.derive_definitions(facts, {})}
    clip = by["clip-on-eyeglasses"]
    assert clip["key"] == "clip-on:eyeglasses" and clip["title"] == "Clip-On Eyeglasses"
    assert clip["rules"][-1]["value"] == "clipon_yes" and clip["count"] == 1
    pol = by["polarized-sunglasses"]
    assert pol["key"] == "polarized:sunglasses" and pol["title"] == "Polarized Sunglasses"
    assert pol["seo_description"].startswith("Shop polarized sunglasses that cut glare online")
    assert "clip-on-sunglasses" not in by and "polarized-eyeglasses" not in by


def test_the_title_says_clip_on_only_for_a_boxed_set():
    plain = build_model_title({"category": "FRAME", "attributes": _frame()})
    assert plain.startswith("Polaroid") and "Clip" not in plain
    assert build_model_title({"category": "FRAME", "attributes": _frame(clip_on=READY)}) == plain
    assert build_model_title({"category": "FRAME", "attributes": _frame(clip_on=IN_BOX)}) == plain + " Clip-On"
    assert build_model_title({"category": "READING_GLASSES", "attributes": _frame(clip_on=IN_BOX)}) == plain


def test_the_description_shows_each_colours_clips_and_an_ordinary_frame_reads_as_main():
    gold = {"sku": "a", "colour": "Gold", "size": "", "attributes": _frame(clip_on=IN_BOX, clip_1="Green polarised")}
    black = {"sku": "b", "colour": "Black", "size": "", "attributes": _frame(colour_code="807", clip_on=READY)}
    html = build_model_description_html("Eyeglasses", gold["attributes"], [gold, black], "p")
    table = html[html.index("Colours and Sizes"):]
    assert "<th>Clip</th>" in table and "<td>Green polarised</td>" in table
    same = build_shopify_description_html("Eyeglasses", _frame(), "p")
    assert "Colour Code" in same and "Frame Code" not in same


def _listing(*colours, ecom=None):
    """_model_content for one model whose colours are (colour_code, attrs)."""
    from api.services.shopify_push import listing

    members, twins, values = [], {}, {}
    for code, extra in colours:
        sku = f"FR-{code}"
        doc = {"sku": sku, "category": "FRAME", "brand": "Polaroid", "ecom": dict(ecom or {}),
               "attributes": _frame(colour_code=code, **extra)}
        members.append(doc)
        twins[sku] = doc
        values[sku] = {"option_color": code, "option_size": ""}
    return listing._model_content(None, members[0], members[0], members, values, ["Color"], twins)


def test_the_listing_title_follows_the_listing_clip_on_tag_not_the_lead():
    plain = build_model_title({"category": "FRAME", "attributes": _frame()})
    plain_handle = build_model_handle({"category": "FRAME", "attributes": _frame()})
    boxed = {"clip_on": IN_BOX, "clip_1": "Green polarised"}
    for colours in (
        [("086", boxed), ("807", {"clip_on": READY})],  # lead boxed
        [("807", {"clip_on": READY}), ("086", boxed)],  # lead clip-ready
        [("807", {}), ("086", boxed)],  # lead ordinary
    ):
        out = _listing(*colours)
        assert "clipon_yes" in out["tags"]
        assert out["title"] == plain + " Clip-On"
        # A NEW listing's permanent URL is the slug of that same title.
        assert out["handle"] == plain_handle + "-clip-on"
        # A live listing keeps its handle (no URL ever breaks).
        assert _listing(*colours, ecom={"shopify_product_id": "gid://shopify/Product/1"})["handle"] is None
    for colours in ([("807", {"clip_on": READY}), ("086", {})], [("807", {}), ("086", {})]):
        out = _listing(*colours)
        assert "clipon_yes" not in out["tags"] and out["title"] == plain
        assert out["handle"] == plain_handle


def test_a_clip_ready_colour_is_labelled_clip_not_included_on_the_website():
    gold = {"sku": "a", "colour": "Gold", "size": "", "attributes": _frame(clip_on=IN_BOX, clip_1="Green polarised")}
    black = {"sku": "b", "colour": "Black", "size": "", "attributes": _frame(colour_code="807", clip_on=READY)}
    html = build_model_description_html("Eyeglasses", gold["attributes"], [gold, black], "p")
    table = html[html.index("Colours and Sizes"):]
    assert "<td>Black</td><td>Clip not included - a matching clip can be ordered in store</td>" in table
    assert "<td>Gold</td><td>Clip(s) included</td><td>Green polarised</td>" in table
    alone = build_shopify_description_html("Eyeglasses", _frame(clip_on=READY), "p")
    assert "a matching clip can be ordered in store" in alone
    assert "Clip" not in build_shopify_description_html("Eyeglasses", _frame(), "p").replace("Click", "")


# ---------------------------------------------------------------------------
# 6. The Catalog Dictionary shows the fixed lists and can never replace them
# ---------------------------------------------------------------------------


def test_a_saved_dictionary_list_never_replaces_the_fixed_clip_lists():
    from api.services import catalog_dictionary as cd

    raw = {cd.GLOBAL_SCOPE: {"clip_1": ["Purple polarised"]}, "FRAME": {"clip_on": ["Yes"]}}
    frame = cd.merged_field_options(raw, "FRAME")
    assert frame["clip_on"] == list(pm.CLIP_ON_VALUES) and frame["clip_1"] == list(pm.CLIP_VALUES)
    assert cd.merged_field_options(raw, "SUNGLASS")["clip_1"] == ["Purple polarised"]


def test_the_dictionary_lists_the_fixed_lists_and_refuses_to_edit_them(monkeypatch):
    from fastapi import HTTPException

    from api.routers import catalog_field_options as cfo

    monkeypatch.setattr(cfo, "_coll", lambda: None)
    out = asyncio.run(cfo.list_field_options(current_user={"user_id": "u"}))
    assert out["fields"]["clip_on"] == list(pm.CLIP_ON_VALUES)
    assert out["fields"]["clip_3"] == list(pm.CLIP_VALUES)
    assert set(out["fixed_fields"]) == {"clip_on", "clip_1", "clip_2", "clip_3"}
    with pytest.raises(HTTPException) as e:
        asyncio.run(cfo.replace_field_options("clip_1", {"items": ["Purple polarised"]}, {"user_id": "u"}))
    assert e.value.status_code == 400


# ---------------------------------------------------------------------------
# 7. PUT /catalog/products/{id} (Quick Add review edit) and the GST audit
# ---------------------------------------------------------------------------


@pytest.fixture()
def catalog_env(monkeypatch):
    import api.dependencies as deps_mod
    import api.services.cache as cache_mod
    from api.routers import catalog as catalog_mod
    from database.connection import MockCollection
    from database.repositories.product_repository import ProductRepository

    class _Audit:
        def create(self, row):
            return row

    class _Cache:
        TTL_MEDIUM = 300

        def get(self, k):
            return None

        def set(self, k, v, ttl=0):
            pass

        def delete_pattern(self, pattern):
            pass

    catalog_mod.CATALOG_PRODUCTS.clear()
    repo = ProductRepository(MockCollection("products"))
    monkeypatch.setattr(catalog_mod, "_get_db", lambda: None)
    monkeypatch.setattr(deps_mod, "get_product_repository", lambda: repo)
    monkeypatch.setattr(deps_mod, "get_audit_repository", lambda: _Audit())
    monkeypatch.setattr(cache_mod, "cache", _Cache())
    yield catalog_mod, repo
    catalog_mod.CATALOG_PRODUCTS.clear()


def _catalog_put(catalog_mod, pid, payload):
    user = {"user_id": "u-1", "username": "editor", "roles": ["ADMIN"], "active_store_id": "S1"}
    inp = catalog_mod.ProductUpdateInput(**payload)
    return asyncio.run(catalog_mod.update_catalog_product(pid, inp, user))


def test_the_catalogue_put_moves_a_twin_and_its_spine_both_ways(catalog_env):
    catalog_mod, repo = catalog_env
    doc = {
        "id": "clipput1", "sku": "FRCLIPPUT1", "category": "FRAME", "brand": "Polaroid",
        "hsn_code": "900311", "gst_rate": 5.0, "mrp": 5000.0, "offer_price": 5000.0,
        "pricing": {"mrp": 5000.0, "offer_price": 5000.0, "discount_category": "PREMIUM"},
        "attributes": _frame(), "is_active": True, "updated_at": "2026-12-01T10:00:00",
    }
    catalog_mod.CATALOG_PRODUCTS[doc["id"]] = doc
    repo.create({"product_id": "clipput1", "id": "clipput1", "sku": "FRCLIPPUT1", "category": "FRAME",
                 "hsn_code": "900311", "gst_rate": 5.0, "mrp": 5000.0, "offer_price": 5000.0})

    # Diff-only payload: just the clip fields, no HSN typed.
    _catalog_put(catalog_mod, "clipput1", {"attributes": {**_frame(), "clip_on": IN_BOX, "clip_1": "Clear"}})
    twin = catalog_mod.CATALOG_PRODUCTS["clipput1"]
    spine = repo.find_by_id("clipput1")
    assert (twin["hsn_code"], twin["gst_rate"]) == ("900410", 18.0)
    assert (spine["hsn_code"], spine["gst_rate"]) == ("900410", 18.0)

    _catalog_put(catalog_mod, "clipput1", {"attributes": {**_frame(), "clip_on": READY, "clip_1": ""}})
    twin = catalog_mod.CATALOG_PRODUCTS["clipput1"]
    spine = repo.find_by_id("clipput1")
    assert (twin["hsn_code"], twin["gst_rate"]) == ("900311", 5.0)
    assert (spine["hsn_code"], spine["gst_rate"]) == ("900311", 5.0)

    # Box it again, then un-set it while typing a different HSN: the typed one wins.
    _catalog_put(catalog_mod, "clipput1", {"attributes": {**_frame(), "clip_on": IN_BOX, "clip_1": "Clear"}})
    _catalog_put(catalog_mod, "clipput1", {"hsn_code": "900319",
                                          "attributes": {**_frame(), "clip_on": READY, "clip_1": ""}})
    twin = catalog_mod.CATALOG_PRODUCTS["clipput1"]
    spine = repo.find_by_id("clipput1")
    assert (twin["hsn_code"], twin["gst_rate"]) == ("900319", 5.0)
    assert (spine["hsn_code"], spine["gst_rate"]) == ("900319", 5.0)


def test_the_gst_audit_passes_a_boxed_set_at_900410_and_flags_an_ordinary_frame_there(monkeypatch):
    from api.routers.reports import inventory

    rows = [
        {"product_id": "boxed", "category": "FRAME", "hsn_code": "900410", "gst_rate": 18.0,
         "attributes": _frame(clip_on=IN_BOX, clip_1="Clear")},
        {"product_id": "plain", "category": "FRAME", "hsn_code": "900410", "gst_rate": 18.0,
         "attributes": _frame()},
        {"product_id": "ready", "category": "FRAME", "hsn_code": "900311", "gst_rate": 5.0,
         "attributes": _frame(clip_on=READY)},
    ]

    class _Coll:
        def find(self, _q):
            return iter(rows)

    class _Db:
        is_connected = True

        def get_collection(self, _name):
            return _Coll()

    monkeypatch.setattr(inventory, "get_db", lambda: _Db())
    out = asyncio.run(inventory.tax_code_audit(store_id=None, current_user={"user_id": "u"}))
    assert [r["product_id"] for r in out["data"]] == ["plain"]
