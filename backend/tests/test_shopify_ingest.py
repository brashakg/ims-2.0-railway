"""
IMS 2.0 - Shopify online-order ingestion tests (Council B10)
============================================================
IMS is the GST invoice system-of-record for online (bettervision.in / Shopify)
orders. These tests pin the load-bearing guarantees of
api.services.shopify_ingest.ingest_shopify_order:

  Idempotency (revenue must never double-count)
    - ingesting the SAME Shopify order payload twice -> exactly ONE IMS order +
      ONE invoice (the second call returns status "duplicate", same order id).
    - a replayed X-Shopify-Webhook-Id short-circuits (status "replayed").

  GST place-of-supply (the whole reason IMS mints the invoice)
    - inter-state delivery (buyer state != store state) -> IGST, CGST/SGST = 0.
    - intra-state delivery (buyer state == store state) -> CGST + SGST, IGST = 0.
    - the per-line rate resolves via resolve_gst_rate (5% optical-dominant
      default; an explicit 18% category -> 18%).

  Channel + fail-soft
    - the IMS order is tagged channel='ONLINE'.
    - no DB -> "simulated", never a crash.

These run pure (no network, no real Mongo): an in-memory fake DB + a real
OrderRepository wrapped around a fake collection exercises the real invoice
serial allocator (counters $inc) and the real _build_invoice_gst_split.
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("JWT_SECRET_KEY", "test_x")
# Pin inclusive pricing so the assertions are deterministic regardless of env.
os.environ["GST_PRICING_MODE"] = "inclusive"

from api.services import online_fulfillment_route, online_order_mapper, shopify_ingest


# ---------------------------------------------------------------------------
# Minimal in-memory Mongo emulator (just what the ingest path touches).
# ---------------------------------------------------------------------------


class FakeCollection:
    def __init__(self, name: str, database: "FakeDB"):
        self._name = name
        self.database = database  # next_invoice_number reads .database["counters"]
        self.docs: list = []
        self._unique_fields: set = set()

    # --- index registration (we only honour the unique ones we care about) ---
    def create_index(self, keys, **kwargs):
        if kwargs.get("unique"):
            if isinstance(keys, str):
                self._unique_fields.add(keys)
        return None

    def _violates_unique(self, doc) -> bool:
        for f in self._unique_fields:
            val = doc.get(f) if f != "_id" else doc.get("_id")
            if val is None:
                continue
            for d in self.docs:
                existing = d.get(f) if f != "_id" else d.get("_id")
                if existing == val:
                    return True
        # _id is always unique in Mongo
        if "_id" in doc:
            for d in self.docs:
                if d.get("_id") == doc.get("_id"):
                    return True
        return False

    def insert_one(self, doc):
        if self._violates_unique(doc):
            raise _DuplicateKeyError("E11000 duplicate key error")
        self.docs.append(dict(doc))
        return type("R", (), {"inserted_id": doc.get("_id")})()

    def find_one(self, filter_=None, projection=None):
        for d in self.docs:
            if _match(d, filter_):
                return dict(d)
        return None

    def find(self, filter_=None, projection=None):
        return [dict(d) for d in self.docs if _match(d, filter_)]

    def find_one_and_update(self, filter_, update, upsert=False, return_document=None):
        target = None
        for d in self.docs:
            if _match(d, filter_):
                target = d
                break
        if target is None and upsert:
            target = dict(filter_)
            self.docs.append(target)
        if target is None:
            return None
        for op, fields in (update or {}).items():
            if op == "$inc":
                for k, v in fields.items():
                    target[k] = (target.get(k) or 0) + v
            elif op == "$set":
                for k, v in fields.items():
                    target[k] = v
        return dict(target)

    def update_one(self, filter_, update, upsert=False):
        for d in self.docs:
            if _match(d, filter_):
                for k, v in (update.get("$set") or {}).items():
                    *path, leaf = k.split(".")
                    tgt = d
                    for part in path:
                        tgt = tgt.setdefault(part, {})
                    tgt[leaf] = v
                return type("R", (), {"modified_count": 1, "matched_count": 1})()
        return type("R", (), {"modified_count": 0, "matched_count": 0})()


class _DuplicateKeyError(Exception):
    pass


def _get(doc, key):
    """A dotted path, as Mongo reads it (missing -> None)."""
    for part in key.split("."):
        doc = doc.get(part) if isinstance(doc, dict) else None
    return doc


def _match(doc, filter_) -> bool:
    if not filter_:
        return True
    for k, expected in filter_.items():
        if isinstance(expected, dict):
            actual = _get(doc, k)
            for op, op_val in expected.items():
                if op == "$type":
                    if actual is None:
                        return False
                elif op == "$ne":
                    if actual == op_val:
                        return False
                elif op == "$in":
                    if actual not in op_val:
                        return False
                else:
                    return False
        else:
            if _get(doc, k) != expected:
                return False
    return True


class FakeDB:
    is_connected = True

    def __init__(self):
        self._collections: dict = {}

    def __getitem__(self, name):  # counters access: self.collection.database["counters"]
        return self.get_collection(name)

    def get_collection(self, name):
        if name not in self._collections:
            self._collections[name] = FakeCollection(name, self)
        return self._collections[name]


# ---------------------------------------------------------------------------
# Wiring: patch the three dependency getters the service resolves lazily.
# ---------------------------------------------------------------------------


@pytest.fixture
def wired(monkeypatch):
    db = FakeDB()

    # A real OrderRepository on a fake `orders` collection -> exercises the real
    # atomic invoice serial allocator (counters $inc) + ensure_invoice_index.
    from database.repositories.order_repository import OrderRepository

    orders_coll = db.get_collection("orders")
    order_repo = OrderRepository(orders_coll)
    # The physical shops the tests name as ONLINE_FULFILLMENT_STORE_ID: the
    # fallback counts only when it names an ACTIVE physical shop
    # (stores_util.physical_stores), never a typo or a closed shop.
    for sid in ("ST-BOKARO-2", "ST-MAIN-1"):
        db.get_collection("stores").insert_one(
            {"store_id": sid, "store_code": sid, "store_type": "RETAIL", "is_active": True}
        )
    # The invoice mint reads the order's STORE RECORD (no record, no number).
    db.get_collection("stores").insert_one({"store_id": "BV-ONLINE-01", "store_code": "BV-ONLINE-01",
                                         "store_type": "ONLINE", "is_active": True})
    # The shops' company: a shop's GSTIN must be one it holds (shop_gstin).
    db.get_collection("entities").insert_one({"entity_id": "ENT-TEST", "gstins": [
        {"gstin": f"{c}AAAAA0000A1Z5", "state_code": c} for c in ("20", "27")]})

    # No product master / no store doc in these tests: SKU lookup misses (so the
    # category hint path is used) and the store state is supplied by the test
    # via a patched store repo when needed.
    store_state = {"code": "20"}  # Jharkhand, by default

    class _StoreRepo:
        # Since multi-location PR 5 the SHIPPING SHOP bills the order, and a
        # shop without a GSTIN for its state is a loud route problem (task),
        # so the default shop carries a GSTIN registered in its own state.
        def find_by_id(self, store_id):
            code = store_state["code"]
            return {
                "store_id": store_id,
                "store_name": "Test Shop",
                "gstin": f"{code}AAAAA0000A1Z5",
                "state_code": code,
                "entity_id": "ENT-TEST",
            }

    import api.dependencies as deps

    monkeypatch.setattr(deps, "get_order_repository", lambda: order_repo)
    monkeypatch.setattr(deps, "get_product_repository", lambda: None)
    monkeypatch.setattr(deps, "get_store_repository", lambda: _StoreRepo())
    import api.services.print_identity as print_identity

    monkeypatch.setattr(print_identity, "_db", lambda: db)

    return {"db": db, "orders": orders_coll, "store_state": store_state}


def _frame_order(order_id: int, buyer_state: str, price: str = "999.00"):
    """A Shopify orders/create payload: one 5%-GST frame line."""
    return {
        "id": order_id,
        "name": f"#{order_id}",
        "financial_status": "paid",
        "email": "buyer@example.com",
        "customer": {"id": 555, "first_name": "Ravi", "last_name": "Kumar"},
        "shipping_address": {"province": buyer_state, "province_code": buyer_state},
        "line_items": [
            {
                "id": 9001,
                "product_id": 7001,
                "title": "Ray-Ban Frame RB1234",
                "product_type": "Frames",
                "sku": "RB-1234",
                "quantity": 1,
                "price": price,
                "total_discount": "0.00",
            }
        ],
    }


# ---------------------------------------------------------------------------
# Idempotency
# ---------------------------------------------------------------------------


def test_double_ingest_yields_one_order_and_one_invoice(wired):
    payload = _frame_order(1001, buyer_state="20")  # intra-state

    first = shopify_ingest.ingest_shopify_order(wired["db"], payload, topic="orders/create")
    second = shopify_ingest.ingest_shopify_order(wired["db"], payload, topic="orders/create")

    assert first["status"] == "created"
    assert first["order_id"]
    assert first["invoice_number"]

    # Second ingest of the SAME Shopify order id -> duplicate, same IMS order,
    # NO new order doc, NO second invoice.
    assert second["status"] == "duplicate"
    assert second["order_id"] == first["order_id"]
    assert second["invoice_number"] == first["invoice_number"]

    online_orders = [d for d in wired["orders"].docs if d.get("shopify_order_id") == "1001"]
    assert len(online_orders) == 1, "exactly one IMS order for the Shopify order"


def test_replayed_webhook_id_short_circuits(wired):
    payload = _frame_order(1002, buyer_state="20")
    wid = "abcdef-webhook-id-123"

    first = shopify_ingest.ingest_shopify_order(
        wired["db"], payload, webhook_id=wid, topic="orders/create"
    )
    replay = shopify_ingest.ingest_shopify_order(
        wired["db"], payload, webhook_id=wid, topic="orders/create"
    )

    assert first["status"] == "created"
    assert replay["status"] == "replayed"
    assert replay["order_id"] == first["order_id"]
    online_orders = [d for d in wired["orders"].docs if d.get("shopify_order_id") == "1002"]
    assert len(online_orders) == 1


# ---------------------------------------------------------------------------
# GST place-of-supply: IGST vs CGST+SGST
# ---------------------------------------------------------------------------


def test_interstate_delivery_yields_igst(wired):
    wired["store_state"]["code"] = "20"  # supplier: Jharkhand
    payload = _frame_order(2001, buyer_state="27")  # buyer: Maharashtra -> inter-state

    res = shopify_ingest.ingest_shopify_order(wired["db"], payload, topic="orders/create")
    assert res["status"] == "created"
    assert res["interstate"] is True

    order = wired["orders"].find_one({"shopify_order_id": "2001"})
    totals = order["tax_totals"]
    assert totals["igst"] > 0, "inter-state must charge IGST"
    assert totals["cgst"] == 0 and totals["sgst"] == 0
    # taxable + tax reconciles to grand_total.
    assert round(totals["taxable"] + totals["igst"], 2) == order["grand_total"]


def test_intrastate_delivery_yields_cgst_sgst(wired):
    wired["store_state"]["code"] = "20"  # supplier: Jharkhand
    payload = _frame_order(2002, buyer_state="20")  # buyer: Jharkhand -> intra-state

    res = shopify_ingest.ingest_shopify_order(wired["db"], payload, topic="orders/create")
    assert res["status"] == "created"
    assert res["interstate"] is False

    order = wired["orders"].find_one({"shopify_order_id": "2002"})
    totals = order["tax_totals"]
    assert totals["cgst"] > 0 and totals["sgst"] > 0, "intra-state must split CGST+SGST"
    assert totals["igst"] == 0
    # CGST + SGST + taxable reconciles to grand_total.
    assert round(totals["taxable"] + totals["cgst"] + totals["sgst"], 2) == order["grand_total"]


def test_rate_resolves_via_resolve_gst_rate(wired):
    # A frame line (product_type "Frames") resolves to 5% via the category hint.
    payload = _frame_order(3001, buyer_state="20", price="1050.00")
    res = shopify_ingest.ingest_shopify_order(wired["db"], payload, topic="orders/create")
    assert res["status"] == "created"
    order = wired["orders"].find_one({"shopify_order_id": "3001"})
    rates = {round(i["gst_rate"], 2) for i in order["items"]}
    assert rates == {5.0}, "frame -> 5% optical rate via resolve_gst_rate"

    # A sunglass line (product_type "Sunglasses") resolves to 18%.
    sg = _frame_order(3002, buyer_state="20", price="1180.00")
    sg["line_items"][0]["product_type"] = "Sunglasses"
    sg["line_items"][0]["title"] = "Polarized Sunglasses"
    sg["line_items"][0]["sku"] = "SG-9"
    res2 = shopify_ingest.ingest_shopify_order(wired["db"], sg, topic="orders/create")
    order2 = wired["orders"].find_one({"shopify_order_id": "3002"})
    rates2 = {round(i["gst_rate"], 2) for i in order2["items"]}
    assert rates2 == {18.0}, "sunglass -> 18% via resolve_gst_rate"


# ---------------------------------------------------------------------------
# Channel tag + fail-soft
# ---------------------------------------------------------------------------


def test_order_tagged_channel_online(wired):
    payload = _frame_order(4001, buyer_state="20")
    shopify_ingest.ingest_shopify_order(wired["db"], payload, topic="orders/create")
    order = wired["orders"].find_one({"shopify_order_id": "4001"})
    assert order["channel"] == "ONLINE"
    assert order["source"] == "shopify"
    # Shopify "paid" -> the IMS online order is PAID on ingestion.
    assert order["payment_status"] == "PAID"


def test_no_db_simulates_without_crashing():
    payload = _frame_order(5001, buyer_state="20")
    res = shopify_ingest.ingest_shopify_order(None, payload, topic="orders/create")
    assert res["status"] == "simulated"
    assert res["shopify_order_id"] == "5001"


def test_non_order_topic_ignored(wired):
    payload = _frame_order(6001, buyer_state="20")
    res = shopify_ingest.ingest_shopify_order(
        wired["db"], payload, topic="products/update"
    )
    assert res["status"] == "ignored"
    assert not [d for d in wired["orders"].docs if d.get("shopify_order_id") == "6001"]


# ---------------------------------------------------------------------------
# Oversell fix: an online order DECREMENTS physical stock (BVI cutover)
# ---------------------------------------------------------------------------


class _FakeProductRepo:
    def find_by_sku(self, sku):
        if sku == "RB-1234":
            return {"product_id": "P-RB", "hsn_code": "9003", "category": "FRAME"}
        return None


class _FakeStockRepo:
    """Records FIFO claims so we can assert the decrement fired with the IMS pid."""

    def __init__(self):
        self.claims = []

    def claim_one_available(self, pid, store_id, order_id, used):
        self.claims.append((pid, store_id, order_id))
        return f"unit-{len(self.claims)}"


def test_online_order_decrements_physical_stock(wired, monkeypatch):
    """The oversell fix: ingesting an online order FIFO-claims the sold
    serialized units (so a walk-in can't sell the same unit), keyed by the IMS
    product_id (resolved via SKU), at the fulfillment store.

    The fulfilment store is pinned to a PHYSICAL shop here. It used to be left
    to default to the online billing store (BV-ONLINE-01), but an ONLINE store
    is pooled and stockless -- claiming a unit there fakes a fulfilment nobody
    can ship -- so that is now refused (see
    test_online_preferred_store_is_never_claimed_against below)."""
    import api.dependencies as deps
    from api.routers import orders as orders_mod

    monkeypatch.setenv("ONLINE_FULFILLMENT_STORE_ID", "ST-BOKARO-2")
    monkeypatch.setattr(deps, "get_product_repository", lambda: _FakeProductRepo())
    stock = _FakeStockRepo()
    monkeypatch.setattr(orders_mod, "get_stock_repository", lambda: stock)

    res = shopify_ingest.ingest_shopify_order(
        wired["db"], _frame_order(7100, buyer_state="20"), topic="orders/create"
    )
    assert res["status"] == "created"
    # Exactly one unit claimed, by the IMS product_id (NOT the Shopify 7001),
    # at the configured PHYSICAL fulfillment store.
    assert len(stock.claims) == 1
    assert stock.claims[0][0] == "P-RB"
    assert stock.claims[0][1] == "ST-BOKARO-2"


def test_online_preferred_store_is_never_claimed_against(wired, monkeypatch):
    """With ONLINE_FULFILLMENT_STORE_ID unset and no routing, the order bills to
    the ONLINE billing store. That store is pooled and stockless, so any
    AVAILABLE unit on it is a phantom: claiming it would report the order as
    fulfilled (claimed == expected), file a ship task at a shop with no shelf,
    and leave the real unit undecremented -- a silent oversell. The claim must
    refuse it. Nor is another shop GUESSED as the seller from its stock count
    (money panel round 3): nothing is claimed, the miss is loud."""
    import api.dependencies as deps
    from api.routers import orders as orders_mod

    monkeypatch.delenv("ONLINE_FULFILLMENT_STORE_ID", raising=False)
    monkeypatch.setattr(deps, "get_product_repository", lambda: _FakeProductRepo())
    # The phantom sits on the ONLINE store; a real unit sits at a real shop.
    stock = _FakeStockRepoPerStore({"BV-ONLINE-01": 3, "ST-BOKARO-2": 5})
    monkeypatch.setattr(orders_mod, "get_stock_repository", lambda: stock)
    monkeypatch.setattr(
        online_fulfillment_route, "_stock_by_store", lambda db, pid: {"ST-BOKARO-2": 5}
    )
    monkeypatch.setattr(deps, "get_task_repository", lambda: _FakeTaskRepo())

    res = shopify_ingest.ingest_shopify_order(
        wired["db"], _frame_order(7150, buyer_state="20"), topic="orders/create"
    )
    assert res["status"] == "created"
    claimed_stores = [c[1] for c in stock.claims]
    assert "BV-ONLINE-01" not in claimed_stores
    assert claimed_stores == []
    order = wired["orders"].find_one({"shopify_order_id": "7150"})
    assert [p["code"] for p in order["fulfillment_route"]["problems"]] == ["SELLER_UNKNOWN"]
    assert order["fulfillment_hold"] is True


def test_online_order_unmapped_sku_skips_decrement(wired, monkeypatch):
    """A line whose SKU has no IMS product is NOT our serialized stock -> no
    decrement attempted (fail-soft, never blocks the booked order)."""
    import api.dependencies as deps
    from api.routers import orders as orders_mod

    monkeypatch.setattr(deps, "get_product_repository", lambda: _FakeProductRepo())
    stock = _FakeStockRepo()
    monkeypatch.setattr(orders_mod, "get_stock_repository", lambda: stock)

    order = _frame_order(7101, buyer_state="20")
    order["line_items"][0]["sku"] = "NOT-IN-IMS"
    res = shopify_ingest.ingest_shopify_order(wired["db"], order, topic="orders/create")
    assert res["status"] == "created"  # invoice still booked
    assert stock.claims == []  # nothing claimed


class _FakeStockRepoNoStock:
    """A stock repo with NOTHING available -> every FIFO claim returns None."""

    def claim_one_available(self, pid, store_id, order_id, used):
        return None


def test_online_order_underclaim_records_loud_stock_miss(wired, monkeypatch):
    """FAIL-LOUD: when a paid online order cannot claim all its physical units
    (out of on-hand at the fulfillment store), the invoice still books BUT an
    `online_stock_miss` doc is written so the oversell surfaces (sync-health +
    Sentry) instead of slipping by as a warning."""
    import api.dependencies as deps
    from api.routers import orders as orders_mod

    # A shop IS named (the documented fallback): a route that names none
    # claims nothing and is no oversell (SELLER_UNKNOWN owns it, below).
    monkeypatch.setenv("ONLINE_FULFILLMENT_STORE_ID", "ST-BOKARO-2")
    monkeypatch.setattr(deps, "get_product_repository", lambda: _FakeProductRepo())
    monkeypatch.setattr(
        orders_mod, "get_stock_repository", lambda: _FakeStockRepoNoStock()
    )

    res = shopify_ingest.ingest_shopify_order(
        wired["db"], _frame_order(7102, buyer_state="20"), topic="orders/create"
    )
    assert res["status"] == "created"  # paid order is NEVER blocked
    misses = wired["db"].get_collection("online_stock_miss").docs
    assert len(misses) == 1, "an unfulfillable online order must record a stock miss"
    assert misses[0]["reason"] == "under_claim"
    assert misses[0]["resolved"] is False
    assert misses[0]["detail"]["expected"] == 1
    assert misses[0]["detail"]["claimed"] == 0


def test_a_pre_order_line_with_no_unit_waits_for_stock_not_an_oversell(wired, monkeypatch):
    """Owner 2026-10-19: a PRE-ORDER product sells at 0 stock. Its line with no
    unit to claim is booked as a pre-order awaiting stock -- no
    online_stock_miss row, no P1 oversell task -- held under its own text so
    clear-hold claims the unit once it is in. The same order for a STANDARD
    product (no page type) is still the oversell above. Drop the pre-order
    branch in _claim_online_units -> the miss row appears -> fails."""
    import api.dependencies as deps
    from api.routers import orders as orders_mod

    monkeypatch.setenv("ONLINE_FULFILLMENT_STORE_ID", "ST-BOKARO-2")
    monkeypatch.setattr(deps, "get_product_repository", lambda: _FakeProductRepo())
    monkeypatch.setattr(orders_mod, "get_stock_repository", lambda: _FakeStockRepoNoStock())
    task_repo = _FakeTaskRepo()
    monkeypatch.setattr(deps, "get_task_repository", lambda: task_repo)
    wired["db"].get_collection("products").insert_one({
        "product_id": "P-RB", "sku": "RB-1234",
        "attributes": {"web_page_type": "PRE_ORDER", "preorder_ship_days": 12},
    })
    wired["db"].get_collection("system_settings").insert_one({"_id": "default", "web_page_types_enabled": True})

    res = shopify_ingest.ingest_shopify_order(
        wired["db"], _frame_order(7103, buyer_state="20"), topic="orders/create"
    )
    assert res["status"] == "created"
    assert wired["db"].get_collection("online_stock_miss").docs == []
    order = wired["orders"].find_one({"shopify_order_id": "7103"})
    assert order["preorder_awaiting_stock"] == [
        {"product_id": "P-RB", "sku": "RB-1234", "qty": 1, "ship_days": 12, "store_id": "ST-BOKARO-2"}
    ]
    assert order["fulfillment_hold"] is True
    assert order["stock_miss_reason"] == shopify_ingest.PREORDER_WAIT_REASON
    assert order["stock_hold_reason"] == shopify_ingest.PREORDER_WAIT_REASON
    refs = [t["source_ref"] for t in task_repo.created]
    assert f"online_preorder:{order['order_id']}:ST-BOKARO-2" in refs
    assert not [r for r in refs if r.startswith("online_stock_miss")]

    # A standard product: the same shortfall is the oversell it always was.
    wired["db"].get_collection("products").update_one(
        {"product_id": "P-RB"}, {"$set": {"attributes": {"web_page_type": "STANDARD"}}}
    )
    shopify_ingest.ingest_shopify_order(
        wired["db"], _frame_order(7104, buyer_state="20"), topic="orders/create"
    )
    misses = wired["db"].get_collection("online_stock_miss").docs
    assert len(misses) == 1 and misses[0]["reason"] == "under_claim"
    std = wired["orders"].find_one({"shopify_order_id": "7104"})
    assert std["stock_miss_reason"] == shopify_ingest.STOCK_MISS_REASON
    assert "preorder_awaiting_stock" not in std


# ---------------------------------------------------------------------------
# Clinical FLAG & HOLD: spectacle-lens online orders missing a valid Rx
# A paid online sale is NEVER refused -- a prescription-lens line without a
# valid customer-matching non-expired Rx is BOOKED but flagged rx_pending +
# fulfillment_hold, and ONE follow-up task is raised.
# ---------------------------------------------------------------------------


def _lens_order(order_id: int, *, sku="OL-1", with_rx=None, sph=None, properties=None):
    """A Shopify order with ONE optical (spectacle) LENS line -> Rx-required."""
    line = {
        "id": 9100,
        "product_id": 7100,
        "title": "Zeiss Single Vision Lens",
        "product_type": "Optical Lens",
        "sku": sku,
        "quantity": 1,
        "price": "1500.00",
        "total_discount": "0.00",
    }
    if with_rx is not None:
        line["prescription_id"] = with_rx
    if sph is not None:
        line["sph"] = sph
    if properties is not None:
        line["properties"] = properties
    return {
        "id": order_id,
        "name": f"#{order_id}",
        "financial_status": "paid",
        "email": "buyer@example.com",
        "customer": {"id": 555, "first_name": "Ravi", "last_name": "Kumar"},
        "shipping_address": {"province": "20", "province_code": "20"},
        "line_items": [line],
    }


class _RxRepo:
    """Minimal prescription repo: a dict of rx_id -> rx doc."""

    def __init__(self, by_id=None, by_customer=None):
        self._by_id = by_id or {}
        self._by_customer = by_customer or {}

    def find_by_id(self, rx_id):
        return self._by_id.get(rx_id)

    def find_by_customer(self, customer_id):
        return self._by_customer.get(str(customer_id), [])


def _valid_rx(rx_id="RX-1", customer_id="555"):
    # prescription_date now -> validity 12 months -> non-expired.
    from datetime import datetime as _dt

    return {
        "prescription_id": rx_id,
        "customer_id": customer_id,
        "prescription_date": _dt.now().isoformat(),
        "validity_months": 12,
    }


def _expired_rx(rx_id="RX-OLD", customer_id="555"):
    return {
        "prescription_id": rx_id,
        "customer_id": customer_id,
        "prescription_date": "2020-01-01T00:00:00",
        "validity_months": 12,
    }


def test_lens_line_no_rx_creates_order_flagged_and_one_task(wired, monkeypatch):
    """(a) spectacle-lens line, NO Rx -> order CREATED with rx_pending=true +
    exactly ONE follow-up task (NOT rejected)."""
    import api.dependencies as deps

    monkeypatch.setattr(deps, "get_prescription_repository", lambda: _RxRepo())

    res = shopify_ingest.ingest_shopify_order(
        wired["db"], _lens_order(8001), topic="orders/create"
    )
    assert res["status"] == "created"  # paid sale NEVER refused
    assert res["rx_pending"] is True

    order = wired["orders"].find_one({"shopify_order_id": "8001"})
    assert order["rx_pending"] is True
    assert order["fulfillment_hold"] is True
    assert "RX_MISSING" in order["rx_hold_reasons"]

    tasks = wired["db"].get_collection("tasks").docs
    hold_tasks = [t for t in tasks if t.get("order_id") == order["order_id"]]
    assert len(hold_tasks) == 1
    assert hold_tasks[0]["task_type"] == "online_rx_hold"
    assert hold_tasks[0]["source"] == "ONLINE_RX_HOLD"


def test_lens_line_with_valid_rx_no_flag_no_task(wired, monkeypatch):
    """(b) spectacle-lens line, valid customer-matching non-expired Rx ->
    no flag, no task. (A named shop ships it: an order no shop is named for
    is held on SELLER_UNKNOWN whatever its Rx.)"""
    import api.dependencies as deps

    monkeypatch.setenv("ONLINE_FULFILLMENT_STORE_ID", "ST-MAIN-1")
    repo = _RxRepo(by_id={"RX-1": _valid_rx("RX-1", "555")})
    monkeypatch.setattr(deps, "get_prescription_repository", lambda: repo)

    res = shopify_ingest.ingest_shopify_order(
        wired["db"], _lens_order(8002, with_rx="RX-1"), topic="orders/create"
    )
    assert res["status"] == "created"
    assert res["rx_pending"] is False

    order = wired["orders"].find_one({"shopify_order_id": "8002"})
    assert order["rx_pending"] is False
    assert order["fulfillment_hold"] is False
    tasks = wired["db"].get_collection("tasks").docs
    assert [t for t in tasks if t.get("order_id") == order["order_id"]] == []


def test_lens_line_finds_customer_rx_without_explicit_link(wired, monkeypatch):
    """A lens line with no explicit Rx id but a valid Rx on the customer's file
    is NOT flagged (the customer fallback lookup resolves it)."""
    import api.dependencies as deps

    repo = _RxRepo(by_customer={"555": [_valid_rx("RX-9", "555")]})
    monkeypatch.setattr(deps, "get_prescription_repository", lambda: repo)

    res = shopify_ingest.ingest_shopify_order(
        wired["db"], _lens_order(8003), topic="orders/create"
    )
    assert res["rx_pending"] is False


def test_frame_line_no_rx_not_flagged(wired, monkeypatch):
    """(c.1) a FRAME line, no Rx -> no flag (frames are EXEMPT)."""
    import api.dependencies as deps

    monkeypatch.setattr(deps, "get_prescription_repository", lambda: _RxRepo())
    res = shopify_ingest.ingest_shopify_order(
        wired["db"], _frame_order(8004, buyer_state="20"), topic="orders/create"
    )
    assert res["rx_pending"] is False
    order = wired["orders"].find_one({"shopify_order_id": "8004"})
    assert order["rx_pending"] is False
    assert wired["db"].get_collection("tasks").docs == []


def test_contact_lens_line_no_rx_not_flagged(wired, monkeypatch):
    """(c.2) a CONTACT-lens line, no Rx -> no flag (contacts are EXEMPT)."""
    import api.dependencies as deps

    monkeypatch.setattr(deps, "get_prescription_repository", lambda: _RxRepo())
    order = _frame_order(8005, buyer_state="20")
    order["line_items"][0]["title"] = "Acuvue Daily Contact Lens"
    order["line_items"][0]["product_type"] = "Contact Lenses"
    order["line_items"][0]["sku"] = "CL-1"
    res = shopify_ingest.ingest_shopify_order(
        wired["db"], order, topic="orders/create"
    )
    assert res["rx_pending"] is False


def test_reingest_does_not_duplicate_task_or_double_flag(wired, monkeypatch):
    """(d) re-ingest the SAME order -> duplicate, NO second task, still one flag."""
    import api.dependencies as deps

    monkeypatch.setattr(deps, "get_prescription_repository", lambda: _RxRepo())
    payload = _lens_order(8006)

    first = shopify_ingest.ingest_shopify_order(wired["db"], payload, topic="orders/create")
    second = shopify_ingest.ingest_shopify_order(wired["db"], payload, topic="orders/create")

    assert first["status"] == "created" and first["rx_pending"] is True
    assert second["status"] == "duplicate"

    orders = [d for d in wired["orders"].docs if d.get("shopify_order_id") == "8006"]
    assert len(orders) == 1  # single order doc (single flag)
    tasks = wired["db"].get_collection("tasks").docs
    hold_tasks = [t for t in tasks if t.get("order_id") == orders[0]["order_id"]]
    assert len(hold_tasks) == 1  # exactly ONE task despite the re-ingest


def test_out_of_range_power_still_created_reason_recorded(wired, monkeypatch):
    """(e) out-of-range power -> still CREATED, reason recorded (data error caught
    for staff, not dropped)."""
    import api.dependencies as deps

    # Valid Rx is on file so the ONLY problem is the bad power on the line.
    repo = _RxRepo(by_id={"RX-1": _valid_rx("RX-1", "555")})
    monkeypatch.setattr(deps, "get_prescription_repository", lambda: repo)

    # sph = +99.00 is far outside the -20..+20 clinical range.
    payload = _lens_order(8007, with_rx="RX-1", sph="99.00")
    res = shopify_ingest.ingest_shopify_order(wired["db"], payload, topic="orders/create")
    assert res["status"] == "created"
    assert res["rx_pending"] is True

    order = wired["orders"].find_one({"shopify_order_id": "8007"})
    assert "RX_POWER_OUT_OF_RANGE" in order["rx_hold_reasons"]
    assert "99" in order["rx_hold_reason"]


def test_expired_rx_lens_line_flagged(wired, monkeypatch):
    """An EXPIRED linked Rx on a lens line flags the order (online has no
    Store-Manager override -- it holds for the store to refresh the Rx)."""
    import api.dependencies as deps

    repo = _RxRepo(by_id={"RX-OLD": _expired_rx("RX-OLD", "555")})
    monkeypatch.setattr(deps, "get_prescription_repository", lambda: repo)

    res = shopify_ingest.ingest_shopify_order(
        wired["db"], _lens_order(8008, with_rx="RX-OLD"), topic="orders/create"
    )
    assert res["status"] == "created"
    assert res["rx_pending"] is True
    order = wired["orders"].find_one({"shopify_order_id": "8008"})
    assert "RX_NOT_FOUND" in order["rx_hold_reasons"]


def test_rx_powers_from_line_properties(wired, monkeypatch):
    """A lens line carrying powers via Shopify line-item `properties` is power-
    validated too (out-of-range -> flagged)."""
    import api.dependencies as deps

    repo = _RxRepo(by_id={"RX-1": _valid_rx("RX-1", "555")})
    monkeypatch.setattr(deps, "get_prescription_repository", lambda: repo)

    payload = _lens_order(
        8009,
        with_rx="RX-1",
        properties=[{"name": "cyl", "value": "9.99"}],  # out of -6..+6 range
    )
    res = shopify_ingest.ingest_shopify_order(wired["db"], payload, topic="orders/create")
    assert res["rx_pending"] is True
    order = wired["orders"].find_one({"shopify_order_id": "8009"})
    assert "RX_POWER_OUT_OF_RANGE" in order["rx_hold_reasons"]


# ---------------------------------------------------------------------------
# Relocation (owner 2026-07-05, narrowed by multi-location PR 5): when the shop
# an order is assigned to can't cover it, the WHOLE order moves to one shop that
# holds every unit (never a per-line split, Q2), that shop bills + claims it and
# gets a ship task. ONLINE_FULFILLMENT_FALLBACK=off pins the assigned shop.
# ---------------------------------------------------------------------------


class _FakeStockRepoPerStore:
    """Available units per store: {store_id: n}. Claims consume the pool."""

    def __init__(self, pools):
        self.pools = dict(pools)
        self.claims = []

    def claim_one_available(self, pid, store_id, order_id, used):
        if self.pools.get(store_id, 0) > 0:
            self.pools[store_id] -= 1
            self.claims.append((pid, store_id, order_id))
            return f"unit-{store_id}-{len(self.claims)}"
        return None


class DuplicateKeyError(Exception):
    """Matched by class name, as BaseRepository.create does."""


class _FakeTaskRepo:
    """No active task is ever reported (as after an admin closed it); a fixed
    task_id is the _id, so a second insert of it is refused, as in Mongo."""

    def __init__(self):
        self.created = []

    def find_many(self, q):
        return []

    def find_by_id(self, task_id):
        return next((t for t in self.created if t["task_id"] == task_id), None)

    def create(self, task, raise_on_duplicate=False):
        if self.find_by_id(task["task_id"]) is not None:
            if raise_on_duplicate:
                raise DuplicateKeyError("E11000 duplicate key")
            return None
        self.created.append(task)
        return task


def _wire_fallback(monkeypatch, stock):
    import api.dependencies as deps
    from api.routers import orders as orders_mod

    monkeypatch.setattr(deps, "get_product_repository", lambda: _FakeProductRepo())
    monkeypatch.setattr(orders_mod, "get_stock_repository", lambda: stock)
    # The fake Mongo has no aggregate(); the holdings are the fake pools (a
    # stockless ONLINE store is never a holder -- the real reader drops it).
    monkeypatch.setattr(
        online_fulfillment_route,
        "_stock_by_store",
        lambda db, pid: {
            s: n for s, n in stock.pools.items() if n > 0 and "ONLINE" not in s
        },
    )
    task_repo = _FakeTaskRepo()
    monkeypatch.setattr(deps, "get_task_repository", lambda: task_repo)
    return task_repo


def test_no_routing_never_claims_at_a_shop_guessed_from_stock(wired, monkeypatch):
    """No routing (dark gate) and no fallback set + another store has the unit
    -> that store is NOT guessed as the seller (its GSTIN would issue the tax
    invoice although Shopify never assigned it; money panel round 3). Nothing
    is claimed there, the bucket bills it LOUDLY and the miss holds the order.
    (A MOVE to a shop that holds the order is route_order's, with Shopify's
    routing read: test_online_fulfillment_route R2.)"""
    stock = _FakeStockRepoPerStore({"BV-ONLINE-01": 0, "ST-BOKARO-2": 5})
    task_repo = _wire_fallback(monkeypatch, stock)

    res = shopify_ingest.ingest_shopify_order(
        wired["db"], _frame_order(9100, buyer_state="20"), topic="orders/create"
    )
    assert res["status"] == "created"
    assert stock.claims == []

    order = wired["orders"].find_one({"shopify_order_id": "9100"})
    assert order["store_id"] == "BV-ONLINE-01"
    assert [p["code"] for p in order["fulfillment_route"]["problems"]] == ["SELLER_UNKNOWN"]
    assert order["fulfillment_hold"] is True
    assert not [t for t in task_repo.created if "online_fallback_ship" in t["source_ref"]]
    # Panel round 5: no false oversell for an order no shop was named for --
    # the SELLER_UNKNOWN hold keeps its own reason and task.
    assert wired["db"].get_collection("online_stock_miss").docs == []
    assert order["stock_hold_reason"] == order["fulfillment_route"]["problems"][0]["message"]
    assert not [t for t in task_repo.created if "online_stock_miss" in t["source_ref"]]


def test_fallback_prefers_configured_store_when_it_has_stock(wired, monkeypatch):
    """When the preferred store CAN cover the line, no fallback store is
    touched and no ship task is raised.

    The preferred store is a PHYSICAL shop here: an ONLINE preferred store is
    now skipped outright (it holds no pickable stock), so using BV-ONLINE-01
    would no longer be testing "preferred store wins"."""
    monkeypatch.setenv("ONLINE_FULFILLMENT_STORE_ID", "ST-MAIN-1")
    stock = _FakeStockRepoPerStore({"ST-MAIN-1": 3, "ST-BOKARO-2": 5})
    task_repo = _wire_fallback(monkeypatch, stock)

    res = shopify_ingest.ingest_shopify_order(
        wired["db"], _frame_order(9101, buyer_state="20"), topic="orders/create"
    )
    assert res["status"] == "created"
    assert stock.claims == [("P-RB", "ST-MAIN-1", res["order_id"])]
    order = wired["orders"].find_one({"shopify_order_id": "9101"})
    assert order["fulfillment_stores"] == ["ST-MAIN-1"]
    assert task_repo.created == []


def test_fallback_disabled_by_env_records_miss(wired, monkeypatch):
    """ONLINE_FULFILLMENT_FALLBACK=off -> old behaviour: preferred store only,
    and an empty preferred store records the loud stock miss."""
    monkeypatch.setenv("ONLINE_FULFILLMENT_FALLBACK", "off")
    monkeypatch.setenv("ONLINE_FULFILLMENT_STORE_ID", "ST-MAIN-1")
    stock = _FakeStockRepoPerStore({"BV-ONLINE-01": 0, "ST-MAIN-1": 0, "ST-BOKARO-2": 5})
    _wire_fallback(monkeypatch, stock)

    res = shopify_ingest.ingest_shopify_order(
        wired["db"], _frame_order(9102, buyer_state="20"), topic="orders/create"
    )
    assert res["status"] == "created"  # invoice still books
    assert stock.claims == []
    misses = wired["db"].get_collection("online_stock_miss").docs
    assert len(misses) == 1 and misses[0]["reason"] == "under_claim"


def test_fallback_exhausted_still_records_miss(wired, monkeypatch):
    """No store anywhere has the unit -> stock miss records with the tried
    stores, exactly like the old single-store under-claim."""
    monkeypatch.setenv("ONLINE_FULFILLMENT_STORE_ID", "ST-BOKARO-2")
    stock = _FakeStockRepoPerStore({"BV-ONLINE-01": 0, "ST-BOKARO-2": 0})
    _wire_fallback(monkeypatch, stock)

    res = shopify_ingest.ingest_shopify_order(
        wired["db"], _frame_order(9103, buyer_state="20"), topic="orders/create"
    )
    assert res["status"] == "created"
    misses = wired["db"].get_collection("online_stock_miss").docs
    assert len(misses) == 1
    assert misses[0]["detail"]["claimed"] == 0


# ---------------------------------------------------------------------------
# Stock-miss FLAG-AND-HOLD + task (launch-gate P1): a paid online order that
# cannot claim its stock used to book CONFIRMED with its only trace a
# sync-page tile + a Sentry error -- surfaces no store ever opens. Now the
# order goes on fulfillment_hold (the flag the orders screens already badge
# and the lifecycle transitions already refuse) and ONE P1 system task lands
# with the fulfilling store's manager, so a human is told TODAY. The order
# still books: Shopify took payment (owner: never lose the sale).
# ---------------------------------------------------------------------------


class _FakeUserRepo:
    """One STORE_MANAGER per store: manager-of-<store_id>."""

    def find_by_role(self, role, store_id=None):
        if role == "STORE_MANAGER" and store_id:
            return [{"user_id": f"manager-of-{store_id}", "roles": [role]}]
        return []


def test_stock_miss_holds_the_order_and_tasks_the_fulfilling_stores_manager(
    wired, monkeypatch
):
    """Stock-miss ingest -> the order books, carries the fulfillment hold the
    orders screens already know how to show, and ONE P1 task exists for the
    fulfilling store, assigned to its manager."""
    import api.dependencies as deps
    from api.routers import orders as orders_mod

    monkeypatch.setenv("ONLINE_FULFILLMENT_STORE_ID", "ST-MAIN-1")
    monkeypatch.setattr(deps, "get_product_repository", lambda: _FakeProductRepo())
    monkeypatch.setattr(
        orders_mod, "get_stock_repository", lambda: _FakeStockRepoNoStock()
    )
    monkeypatch.setattr(online_fulfillment_route, "_stock_by_store", lambda db, pid: {})
    task_repo = _FakeTaskRepo()
    monkeypatch.setattr(deps, "get_task_repository", lambda: task_repo)
    monkeypatch.setattr(deps, "get_user_repository", lambda: _FakeUserRepo())

    res = shopify_ingest.ingest_shopify_order(
        wired["db"], _frame_order(9200, buyer_state="20"), topic="orders/create"
    )
    assert res["status"] == "created", "the paid order must STILL book"

    # The order carries the hold every orders surface reads.
    order = wired["orders"].find_one({"shopify_order_id": "9200"})
    assert order["fulfillment_hold"] is True, (
        "a paid order that could not claim stock must go on fulfillment hold"
    )
    # The stock hold owns its OWN reason field. Riding rx_hold_reason made
    # every surface call it "Rx hold" -- staff chased a prescription that was
    # never the problem (PR #1029 follow-up 2).
    assert "Stock could not be claimed" in order["stock_hold_reason"]
    assert not order.get("rx_hold_reason"), (
        "a stock miss must not write clinical Rx fields"
    )
    assert order["rx_pending"] is False  # a stock hold is NOT an Rx hold

    # ...and the shared classifier + refusal NAME it a stock hold, so the
    # lifecycle 400 no longer misdirects staff to the Rx flow.
    import pytest as _pytest

    assert orders_mod.order_hold_kinds(order) == ["STOCK"]
    with _pytest.raises(Exception) as ei:
        orders_mod.assert_no_active_rx_hold(order)
    assert "stock hold" in str(ei.value.detail)
    assert "Rx hold" not in str(ei.value.detail)

    # ONE P1 task, store-scoped to the fulfilling store, assigned to its manager.
    stock_tasks = [
        t
        for t in task_repo.created
        if t["source_ref"] == f"online_stock_miss:{res['order_id']}"
    ]
    assert len(stock_tasks) == 1, "the store must be actively told TODAY"
    assert stock_tasks[0]["store_id"] == "ST-MAIN-1"
    assert stock_tasks[0]["assigned_to"] == "manager-of-ST-MAIN-1"
    assert stock_tasks[0]["priority"] == "P1"


def test_clean_ingest_raises_no_stock_miss_task_and_no_hold(wired, monkeypatch):
    """The other direction: an order whose units all claim cleanly must NOT be
    held and must NOT task anyone."""
    monkeypatch.setenv("ONLINE_FULFILLMENT_STORE_ID", "ST-MAIN-1")
    stock = _FakeStockRepoPerStore({"ST-MAIN-1": 5})
    task_repo = _wire_fallback(monkeypatch, stock)

    res = shopify_ingest.ingest_shopify_order(
        wired["db"], _frame_order(9201, buyer_state="20"), topic="orders/create"
    )
    assert res["status"] == "created"
    order = wired["orders"].find_one({"shopify_order_id": "9201"})
    assert not order.get("fulfillment_hold"), "a clean claim must not hold the order"
    assert task_repo.created == [], "a clean claim must not task anyone"
    assert wired["db"].get_collection("online_stock_miss").docs == []


# ---------------------------------------------------------------------------
# GUEST checkout (regression): a Shopify GUEST order has customer == None (the
# key is PRESENT but null). Both the Rx-hold customer-id derivation and the
# order-doc customer_id previously did payload.get("customer", {}).get("id") --
# but the {} default only applies when the KEY IS ABSENT, so a present-but-None
# customer made `.get("id")` raise "'NoneType' object has no attribute 'get'".
# In ingest that raised out of the order-doc build; the mapper caught it fail-
# soft and SKIPPED the whole paid order. This is exactly what skipped the one
# live-import order (Shopify id 5582316962041, a Rs 483 CL-care solution guest
# sale). A guest order must ALWAYS book -- with customer_id=None (a guest), NOT
# be dropped. These reproduce the crash (they fail on origin/main) and pin the fix.
# ---------------------------------------------------------------------------


def _guest_order(order_id: int = 5582316962041, price: str = "483.00"):
    """A Shopify GUEST orders/create payload mirroring the live-import skip:
    customer == None, contact_email == None, one line with product_id == None /
    variant_id == None (a CL-care solution -> Rx-exempt ACCESSORIES)."""
    return {
        "id": order_id,
        "name": "44F73DD27C62D47866C3879B02908F22",
        "financial_status": "paid",
        "email": None,
        "contact_email": None,
        # GUEST: the key is present but null (NOT missing).
        "customer": None,
        "shipping_address": None,
        "billing_address": None,
        "line_items": [
            {
                "id": 9200,
                "product_id": None,
                "variant_id": None,
                "title": "Bausch and Lomb Renu Fresh 355ml",
                "product_type": "Solution",
                "sku": "ASBAUSCHANDLOMBRENUFRESH355ML",
                "quantity": 1,
                "price": price,
                "total_discount": "0.00",
            }
        ],
    }


def test_guest_checkout_ingest_books_order_not_skipped(wired, monkeypatch):
    """ingest_shopify_order must BOOK a guest order (customer == None), not raise.
    On origin/main this raises 'NoneType' object has no attribute 'get' out of the
    order-doc build (the customer_id line)."""
    import api.dependencies as deps

    monkeypatch.setattr(deps, "get_prescription_repository", lambda: _RxRepo())

    res = shopify_ingest.ingest_shopify_order(
        wired["db"], _guest_order(), topic="orders/create"
    )
    assert res["status"] == "created", "a paid guest order must always book"
    assert res["rx_pending"] is False  # CL-care solution is Rx-exempt

    order = wired["orders"].find_one({"shopify_order_id": "5582316962041"})
    assert order is not None, "the guest order must be persisted"
    # GUEST: no IMS customer linked (the raw Shopify id is null -> None), and the
    # buyer name falls back to the generic online label. The sale is fully booked.
    assert order["customer_id"] is None
    assert order["customer_name"] == "Online Customer"
    assert order["channel"] == "ONLINE"
    assert order["payment_status"] == "PAID"
    # Money: inclusive extraction keeps the all-in Rs 483.00 the customer paid.
    assert order["grand_total"] == 483.0
    assert order["amount_paid"] == 483.0
    assert order["balance_due"] == 0.0
    assert round(order["subtotal"], 2) == 483.0
    # GST reconciles (taxable + tax == grand_total), whatever the resolved rate.
    assert round(
        sum(i["taxable_value"] + i["tax_amount"] for i in order["items"]), 2
    ) == order["grand_total"]


def test_guest_checkout_mapper_books_order_as_guest(wired, monkeypatch):
    """map_shopify_order must BOOK a guest order and mark it is_guest_order, not
    return {status: skipped}. On origin/main the underlying ingest crash bubbles
    up and the mapper's fail-soft handler skips the whole order."""
    import api.dependencies as deps

    monkeypatch.setattr(deps, "get_prescription_repository", lambda: _RxRepo())
    # No usable phone/email on a guest -> no customer is (or should be) created;
    # pin the customer repo to None so the resolution is deterministic.
    monkeypatch.setattr(deps, "get_customer_repository", lambda: None)

    res = online_order_mapper.map_shopify_order(
        _guest_order(), wired["db"], topic="orders/create"
    )
    assert res["status"] == "created", "the mapper must book the guest order"
    assert res["customer_id"] is None  # guest: no IMS customer resolved

    order = wired["orders"].find_one({"shopify_order_id": "5582316962041"})
    assert order is not None
    # The mapper's _stamp_order_customer nulls the phantom Shopify-id link and
    # marks the sale as an unidentified guest, keeping the money on the order.
    assert order["customer_id"] is None
    assert order["is_guest_order"] is True
    assert order["grand_total"] == 483.0


# ---------------------------------------------------------------------------
# An order first seen already cancelled (orders/cancelled booked as a create)
# ---------------------------------------------------------------------------


def test_cancelled_never_fulfilled_order_takes_no_invoice_serial(wired):
    """Never a sale -> no live GST serial (a cancelled serial is a gap in the
    run). The next real sale still takes the first serial."""
    payload = {**_frame_order(1101, buyer_state="20"),
               "cancelled_at": "2026-10-19T10:00:00+05:30", "fulfillment_status": None}
    res = shopify_ingest.ingest_shopify_order(wired["db"], payload, topic="orders/create")
    assert res["status"] == "created"
    assert res["invoice_number"] is None
    sale = shopify_ingest.ingest_shopify_order(
        wired["db"], _frame_order(1102, buyer_state="20"), topic="orders/create"
    )
    assert sale["invoice_number"] and sale["invoice_number"].endswith("1")


def test_shopify_test_order_books_as_test_with_no_invoice_serial(wired):
    """Owner ruling 27: a Shopify TEST order is visible but never a sale --
    no live serial, no payment row, out of the books and the GST returns, and
    a later fulfil webhook cannot lift it into a sale. A real order still mints."""
    from api.utils.real_sale import is_real_sale, real_sale_match

    res = shopify_ingest.ingest_shopify_order(
        wired["db"], {**_frame_order(1104, buyer_state="20"), "test": True}, topic="orders/create"
    )
    assert res["status"] == "created" and res["invoice_number"] is None
    doc = wired["orders"].find_one({"shopify_order_id": "1104"})
    assert doc["status"] == "TEST" and doc["is_test"] is True
    assert doc["invoice_number"] is None and doc["payments"] == []
    assert not is_real_sale(doc) and not is_real_sale(doc, gst_documents=True)
    for gst in (False, True):
        assert "TEST" in real_sale_match(gst_documents=gst)["status"]["$nin"]

    online_order_mapper._sync_existing_order_status(
        wired["db"], "1104", {"id": 1104, "financial_status": "paid",
                              "fulfillment_status": "fulfilled"})
    after = wired["orders"].find_one({"shopify_order_id": "1104"})
    assert after["status"] == "TEST" and after["payments"] == []

    sale = shopify_ingest.ingest_shopify_order(
        wired["db"], {**_frame_order(1105, buyer_state="20"), "test": False}, topic="orders/create"
    )
    assert sale["invoice_number"] and sale["invoice_number"].endswith("1")


def test_refund_webhook_on_a_shopify_test_order_books_nothing(wired):
    """Owner ruling 27: refunding a test checkout in Shopify (the usual
    cleanup) queues no credit note, writes no ledger row, restocks nothing."""
    from api.services import shopify_refund

    shopify_ingest.ingest_shopify_order(
        wired["db"], {**_frame_order(1106, buyer_state="20"), "test": True}, topic="orders/create"
    )
    res = shopify_refund.handle_shopify_refund(wired["db"], {
        "id": 99106, "order_id": "1106",
        "refund_line_items": [{"line_item_id": 9001, "quantity": 1,
                               "subtotal": "999.00", "total_tax": "0.00"}],
    }, topic="refunds/create")
    assert res == {"status": "skipped", "reason": "test_order", "refund_id": "99106"}
    for coll in ("shopify_refund_review", "credit_note_ledger", "returns"):
        assert wired["db"].get_collection(coll).find_one({}) is None, coll


def test_test_orders_stay_out_of_every_sales_status_filter():
    """Ruling 27: a TEST order is never counted in sales or receivables. The
    report feeder asks the shared not-a-sale list, and no hand-rolled copy of
    the old three-status list is left to forget TEST (one rule, one list)."""
    import pathlib
    import re
    from datetime import datetime
    from api.routers.reports._shared import _orders_in_window

    seen = {}

    class _Repo:
        def find_many(self, flt, limit=100):
            seen.update(flt)
            return []

    _orders_in_window(_Repo(), store_id=None, start_dt=datetime(2026, 11, 1),
                      end_dt=datetime(2026, 11, 2))
    assert "TEST" in seen["status"]["$nin"]

    root = pathlib.Path(__file__).resolve().parents[1]
    old = re.compile(r"""[\[({]\s*["']CANCELLED["'],\s*["']DRAFT["'],\s*["']HISTORICAL["']\s*[\])}]""")
    stale = [str(f.relative_to(root)) for d in ("api", "database") for f in (root / d).rglob("*.py")
             if old.search(f.read_text(encoding="utf-8"))]
    assert stale == []


def test_cancelled_after_fulfilment_keeps_its_invoice_serial(wired):
    payload = {**_frame_order(1103, buyer_state="20"),
               "cancelled_at": "2026-10-19T10:00:00+05:30", "fulfillment_status": "fulfilled"}
    res = shopify_ingest.ingest_shopify_order(wired["db"], payload, topic="orders/create")
    assert res["invoice_number"]


# ---------------------------------------------------------------------------
# Website 1 (PLAN_STATUS 4ac): the IMS invoice is what Shopify CHARGED --
# discount codes, shipping, tax Shopify added on top, to the paisa -- and a
# total that still differs is flagged for an admin, never silently accepted.
# The shipping address rides on the order.
# ---------------------------------------------------------------------------


def _charged(order_id, *, total, price="999.00", qty=1, allocations=None,
             shipping=None, taxes_included=True, line_tax=None):
    payload = _frame_order(order_id, buyer_state="20", price=price)
    line = payload["line_items"][0]
    line["quantity"] = qty
    line["discount_allocations"] = [{"amount": a} for a in (allocations or [])]
    if line_tax is not None:
        line["tax_lines"] = [{"price": line_tax, "rate": 0.05, "title": "IGST"}]
    payload["shipping_lines"] = shipping or []
    payload["taxes_included"] = taxes_included
    payload["total_price"] = total
    payload["shipping_address"] = {
        "name": "Ravi Kumar", "address1": "12 MG Road", "address2": "Flat 3",
        "city": "Bokaro", "province": "Jharkhand", "province_code": "JH",
        "zip": "827001", "country": "India", "phone": "+919800000000",
    }
    return payload


def _book(wired, payload):
    res = shopify_ingest.ingest_shopify_order(wired["db"], payload, topic="orders/create")
    assert res["status"] == "created"
    return wired["orders"].find_one({"shopify_order_id": str(payload["id"])})


def test_discount_code_allocation_bills_what_shopify_charged(wired):
    """A discount code reaches the line as discount_allocations (total_discount
    stays 0.00): the invoice must be Rs 899, not the Rs 999 list price."""
    order = _book(wired, _charged(7101, total="899.00", allocations=["100.00"]))
    assert order["grand_total"] == 899.0
    assert order["total_discount"] == 100.0
    assert order["items"][0]["item_total"] == 899.0
    assert order["shopify_totals_check"]["status"] == "MATCH"


def test_paid_shipping_is_billed_at_the_goods_rate(wired):
    """Rs 99 shipping is part of the supply: billed as its own line, at the
    principal goods line's GST rate, and the total matches Shopify's."""
    order = _book(wired, _charged(
        7102, total="1098.00", shipping=[{"title": "Standard", "price": "99.00"}]
    ))
    assert order["grand_total"] == 1098.0
    ship = [i for i in order["items"] if i["item_type"] == "SHIPPING"]
    assert len(ship) == 1
    assert ship[0]["item_total"] == 99.0
    assert ship[0]["gst_rate"] == order["items"][0]["gst_rate"]
    assert round(ship[0]["taxable_value"] + ship[0]["tax_amount"], 2) == 99.0
    assert order["shipping_charge"] == 99.0
    assert order["shopify_totals_check"]["status"] == "MATCH"
    # The GST split carries the shipping too (tax_totals reconcile to the bill).
    totals = order["tax_totals"]
    assert round(totals["taxable"] + totals["tax"], 2) == 1098.0


def test_free_shipping_code_bills_no_shipping(wired):
    order = _book(wired, _charged(
        7103, total="999.00",
        shipping=[{"title": "Standard", "price": "99.00",
                   "discount_allocations": [{"amount": "99.00"}]}],
    ))
    assert order["grand_total"] == 999.0
    assert not [i for i in order["items"] if i["item_type"] == "SHIPPING"]
    assert order["shipping_charge"] == 0.0
    assert order["shopify_totals_check"]["status"] == "MATCH"
    # No invoice line carries the free-shipping discount, so it is not part of
    # the invoice's discount either (the lines and the total must agree).
    assert order["total_discount"] == 0.0


def test_part_discounted_shipping_bills_what_was_left(wired):
    """Rs 99 shipping with a Rs 50 shipping discount: a Rs 49 shipping line
    carrying the Rs 50 discount, and the total matches what Shopify charged."""
    order = _book(wired, _charged(
        7109, total="1048.00",
        shipping=[{"title": "Standard", "price": "99.00",
                   "discount_allocations": [{"amount": "50.00"}]}],
    ))
    ship = [i for i in order["items"] if i["item_type"] == "SHIPPING"]
    assert len(ship) == 1
    assert ship[0]["item_total"] == 49.0
    assert ship[0]["discount_amount"] == 50.0
    assert order["grand_total"] == 1048.0
    assert order["total_discount"] == 50.0
    assert order["shopify_totals_check"]["status"] == "MATCH"


def _shipped_lens_order(order_id, *, with_rx=None):
    payload = _lens_order(order_id, with_rx=with_rx)
    payload["shipping_lines"] = [{"title": "Standard", "price": "99.00"}]
    payload["total_price"] = "1599.00"
    return payload


def test_shipping_on_a_lens_order_is_not_a_lens(wired, monkeypatch):
    """The shipping line is never a spectacle lens: a lens order with paid
    shipping and a valid explicit Rx is not held, and shipping is not counted
    as frame/lens revenue (its own category)."""
    import api.dependencies as deps

    monkeypatch.setenv("ONLINE_FULFILLMENT_STORE_ID", "ST-MAIN-1")
    repo = _RxRepo(by_id={"RX-1": _valid_rx("RX-1", "555")})
    monkeypatch.setattr(deps, "get_prescription_repository", lambda: repo)

    res = shopify_ingest.ingest_shopify_order(
        wired["db"], _shipped_lens_order(8020, with_rx="RX-1"), topic="orders/create"
    )
    assert res["rx_pending"] is False
    order = wired["orders"].find_one({"shopify_order_id": "8020"})
    assert order["fulfillment_hold"] is False
    ship = [i for i in order["items"] if i["item_type"] == "SHIPPING"][0]
    assert ship["category"] == "SHIPPING"
    assert ship["gst_rate"] == order["items"][0]["gst_rate"]


def test_rx_hold_on_a_shipped_lens_order_names_only_the_lens(wired, monkeypatch):
    import api.dependencies as deps
    import api.services.online_rx_hold as rx_mod

    monkeypatch.setattr(deps, "get_prescription_repository", lambda: _RxRepo())
    seen = {}
    real = rx_mod.evaluate_rx_hold

    def _spy(db, items, customer_id):
        seen["eval"] = real(db, items, customer_id)
        return seen["eval"]

    monkeypatch.setattr(rx_mod, "evaluate_rx_hold", _spy)
    res = shopify_ingest.ingest_shopify_order(
        wired["db"], _shipped_lens_order(8021), topic="orders/create"
    )
    assert res["rx_pending"] is True
    labels = [ln["label"] for ln in seen["eval"]["lines"]]
    assert len(labels) == 1
    assert not [lb for lb in labels if "Shipping charges" in lb]


def test_tax_shopify_added_on_top_is_part_of_what_was_paid(wired):
    """A store not set to 'prices include tax' adds tax on top: the buyer paid
    1050, so the invoice is 1050 (IMS extracts its own GST from it)."""
    order = _book(wired, _charged(
        7104, total="1050.00", price="1000.00", taxes_included=False, line_tax="50.00"
    ))
    assert order["grand_total"] == 1050.0
    assert order["shopify_totals_check"]["status"] == "MATCH"


def test_totals_exact_to_the_paisa(wired):
    order = _book(wired, _charged(7105, total="999.99", price="333.33", qty=3))
    assert order["grand_total"] == 999.99
    assert order["shopify_totals_check"]["status"] == "MATCH"
    assert order["shopify_totals_check"]["difference"] == 0.0


def test_a_total_that_differs_is_flagged_and_an_admin_tasked(wired, monkeypatch):
    import api.dependencies as deps

    task_repo = _FakeTaskRepo()
    monkeypatch.setattr(deps, "get_task_repository", lambda: task_repo)
    order = _book(wired, _charged(7106, total="950.00"))
    check = order["shopify_totals_check"]
    assert check["status"] == "MISMATCH"
    assert check["shopify_total"] == 950.0
    assert check["ims_total"] == 999.0
    assert check["difference"] == -49.0
    tasks = [t for t in task_repo.created
             if t["source_ref"] == f"online_total_mismatch:{order['order_id']}"]
    assert len(tasks) == 1
    assert tasks[0]["priority"] == "P1"


def test_matching_total_raises_no_mismatch_task(wired, monkeypatch):
    import api.dependencies as deps

    task_repo = _FakeTaskRepo()
    monkeypatch.setattr(deps, "get_task_repository", lambda: task_repo)
    _book(wired, _charged(7107, total="999.00"))
    assert not [t for t in task_repo.created
                if str(t.get("source_ref", "")).startswith("online_total_mismatch:")]


def test_shipping_address_is_stored_on_the_order(wired):
    order = _book(wired, _charged(7108, total="999.00"))
    addr = order["shipping_address"]
    assert addr["address1"] == "12 MG Road"
    assert addr["address2"] == "Flat 3"
    assert addr["city"] == "Bokaro"
    assert addr["province"] == "Jharkhand"
    assert addr["zip"] == "827001"
    assert addr["phone"] == "+919800000000"
    assert addr["name"] == "Ravi Kumar"


def test_mismatch_task_raised_again_when_the_first_attempt_was_lost(wired, monkeypatch):
    """The order insert and the admin task are two writes: a crash between
    them must not lose the task -- a replay of the booked order raises it
    (create_system_task dedupes on the same ref, so never twice)."""
    import api.dependencies as deps

    payload = _charged(7110, total="950.00")
    real_raise = shopify_ingest._raise_total_mismatch_task
    monkeypatch.setattr(shopify_ingest, "_raise_total_mismatch_task", lambda *a, **k: None)
    order = _book(wired, payload)  # "crashed" before the task
    monkeypatch.setattr(shopify_ingest, "_raise_total_mismatch_task", real_raise)

    task_repo = _FakeTaskRepo()
    monkeypatch.setattr(deps, "get_task_repository", lambda: task_repo)
    res = shopify_ingest.ingest_shopify_order(wired["db"], payload, topic="orders/create")
    assert res["status"] == "duplicate"
    tasks = [t for t in task_repo.created
             if t["source_ref"] == f"online_total_mismatch:{order['order_id']}"]
    assert len(tasks) == 1
    # Raised once: an admin closing it does not bring it back on the next
    # replay (the fake repo reports no active task, as after a close).
    shopify_ingest.ingest_shopify_order(wired["db"], payload, topic="orders/create")
    assert len(task_repo.created) == 1


def test_two_sweeps_at_once_raise_one_mismatch_task_and_both_stamp(wired, monkeypatch):
    """F-1444-A: two raisers that both read the order before either stamped
    it (a SUPERADMIN run-now over the hourly tick, a deploy rollover) and both
    passed the read-then-write dedupe. The fixed per-episode id makes the
    database refuse the copy; the refused raiser still stamps task_raised
    (the task exists), so the sweep stops feeding."""
    import api.dependencies as deps

    payload = _charged(7111, total="950.00")
    real_raise = shopify_ingest._raise_total_mismatch_task
    monkeypatch.setattr(shopify_ingest, "_raise_total_mismatch_task", lambda *a, **k: None)
    _book(wired, payload)
    monkeypatch.setattr(shopify_ingest, "_raise_total_mismatch_task", real_raise)
    task_repo = _FakeTaskRepo()
    monkeypatch.setattr(deps, "get_task_repository", lambda: task_repo)
    doc = wired["orders"].find_one({"shopify_order_id": "7111"})
    assert not doc["shopify_totals_check"].get("task_raised")

    shopify_ingest._raise_total_mismatch_task(wired["db"], dict(doc))  # sweep 1
    wired["orders"].update_one({"order_id": doc["order_id"]},
                               {"$unset": {"shopify_totals_check.task_raised": ""}})
    shopify_ingest._raise_total_mismatch_task(wired["db"], dict(doc))  # sweep 2, same read
    assert [t["task_id"] for t in task_repo.created] == [
        f"TSK-TMM-{doc['order_id']}-E0-95000-99900"]
    after = wired["orders"].find_one({"order_id": doc["order_id"]})
    assert after["shopify_totals_check"]["task_raised"] is True


# ---------------------------------------------------------------------------
# A Shopify order edit before dispatch (orders/updated) re-reads the check
# from current_total_price, which follows the edit, and the COD courier gate
# reads the stored check.
# ---------------------------------------------------------------------------


def _cod_booked(wired, monkeypatch, order_id, financial_status="pending"):
    """A Rs 1,098 COD web order (Rs 99 of it shipping), booked MATCH, plus
    the admin task repo. financial_status="paid" books it prepaid instead."""
    import api.dependencies as deps

    task_repo = _FakeTaskRepo()
    monkeypatch.setattr(deps, "get_task_repository", lambda: task_repo)
    monkeypatch.setattr(deps, "get_customer_repository", lambda: None)
    payload = {
        **_charged(order_id, total="1098.00", shipping=[{"title": "Standard", "price": "99.00"}]),
        "financial_status": financial_status,
        "current_total_price": "1098.00",
        "updated_at": "2026-11-01T10:00:00+05:30",
    }
    order = _book(wired, payload)
    assert order["shopify_totals_check"]["status"] == "MATCH"
    return payload, order, task_repo


def _edit(wired, payload, current_total, minute, **over):
    """Deliver the orders/updated body Shopify sends after an order edit."""
    body = {**payload, "current_total_price": current_total,
            "updated_at": f"2026-11-01T10:{minute:02d}:00+05:30", **over}
    online_order_mapper.map_shopify_order(body, wired["db"], topic="orders/updated")
    return wired["orders"].find_one({"shopify_order_id": str(payload["id"])})


def _mismatch_tasks(task_repo, order):
    return [t for t in task_repo.created
            if t["source_ref"] == f"online_total_mismatch:{order['order_id']}"]


def test_an_edit_before_dispatch_refreshes_the_check_and_the_cod_gate(wired, monkeypatch):
    from fastapi import HTTPException

    from api.services.delivery_gate import cod_collectable

    payload, order, task_repo = _cod_booked(wired, monkeypatch, 7120)
    assert cod_collectable(order) == 1098.0

    order = _edit(wired, payload, "600.00", minute=1)  # the buyer now owes Rs 600
    check = order["shopify_totals_check"]
    assert check["status"] == "MISMATCH"
    assert check["shopify_total"] == 600.0
    assert check["ims_total"] == 1098.0
    with pytest.raises(HTTPException) as exc:
        cod_collectable(order)  # never collect Rs 1,098 for a Rs 600 order
    assert exc.value.detail["code"] == "COD_ABOVE_SHOPIFY_TOTAL"
    tasks = _mismatch_tasks(task_repo, order)
    assert len(tasks) == 1
    assert tasks[0]["priority"] == "P1"


def test_more_edits_keep_one_task_and_an_edit_back_clears_the_gate(wired, monkeypatch):
    from api.services.delivery_gate import cod_collectable

    payload, order, task_repo = _cod_booked(wired, monkeypatch, 7121)
    _edit(wired, payload, "600.00", minute=1)
    order = _edit(wired, payload, "650.00", minute=2)
    assert order["shopify_totals_check"]["shopify_total"] == 650.0
    # F-1444-A: one task per mismatch EPISODE. The Rs 600 task was closed
    # (the fake repo reports no active task), so the different Rs 650
    # mismatch raises its own task under its own id: a lost alert is worse
    # than a duplicate.
    tasks = _mismatch_tasks(task_repo, order)
    oid = order["order_id"]
    assert [t["task_id"] for t in tasks] == [
        f"TSK-TMM-{oid}-E1-60000-109800", f"TSK-TMM-{oid}-E2-65000-109800"]
    assert order["shopify_totals_check"]["task_raised"] is True
    # The same Rs 650 body delivered again is the same episode: no third.
    _edit(wired, payload, "650.00", minute=3)
    assert len(_mismatch_tasks(task_repo, order)) == 2

    order = _edit(wired, payload, "1098.00", minute=4)
    assert order["shopify_totals_check"]["status"] == "MATCH"
    assert cod_collectable(order) == 1098.0
    assert len(_mismatch_tasks(task_repo, order)) == 2


def test_a_pair_seen_before_is_a_new_episode_after_another_state(wired, monkeypatch):
    """1397-P1 of PR #1444's review: a mismatch pair that comes BACK after a
    different pair (or a MATCH) in between, its first task closed, is a new
    episode with its own task; a fixed id per pair alone met the closed old
    task and stamped task_raised with no open task (the alert lost). The
    fake repo reports no active task, as after an admin closed each one."""
    payload, order, task_repo = _cod_booked(wired, monkeypatch, 7122)
    oid = order["order_id"]
    _edit(wired, payload, "600.00", minute=1)  # episode 1 (closed)
    _edit(wired, payload, "650.00", minute=2)  # episode 2 (closed)
    order = _edit(wired, payload, "600.00", minute=3)  # Rs 600 again
    assert [t["task_id"] for t in _mismatch_tasks(task_repo, order)] == [
        f"TSK-TMM-{oid}-E1-60000-109800", f"TSK-TMM-{oid}-E2-65000-109800",
        f"TSK-TMM-{oid}-E3-60000-109800"]
    assert order["shopify_totals_check"]["task_raised"] is True

    _edit(wired, payload, "1098.00", minute=4)  # MATCH keeps the count
    order = _edit(wired, payload, "600.00", minute=5)  # and Rs 600 once more
    assert order["shopify_totals_check"]["episode"] == 4
    assert len(_mismatch_tasks(task_repo, order)) == 4
    # The same body again is the same run: no fifth.
    _edit(wired, payload, "600.00", minute=6)
    assert len(_mismatch_tasks(task_repo, order)) == 4


@pytest.mark.parametrize("status,over", [
    ("SHIPPED", {}),  # dispatched: the courier already holds the amount
    ("CONFIRMED", {"cancelled_at": "2026-11-01T10:01:00+05:30"}),  # a cancel, not an edit
    ("CONFIRMED", {"updated_at": "2026-11-01T09:59:00+05:30"}),  # an older body
])
def test_no_refresh_once_dispatched_or_for_a_cancel_or_stale_body(wired, monkeypatch, status, over):
    """After dispatch Shopify's current total also nets refunds and returns,
    which IMS answers with credit notes, not invoice edits: no re-check and
    no task. A cancel body or an older body never re-checks either."""
    payload, order, task_repo = _cod_booked(wired, monkeypatch, 7122)
    wired["orders"].update_one({"order_id": order["order_id"]}, {"$set": {"status": status}})
    order = _edit(wired, payload, "600.00", minute=1, **over)
    assert order["shopify_totals_check"]["status"] == "MATCH"
    assert order["shopify_totals_check"]["shopify_total"] == 1098.0
    assert not _mismatch_tasks(task_repo, order)


@pytest.mark.parametrize("status", ["CANCELLED", "VOID", "REFUNDED"])
def test_no_refresh_on_an_order_ims_already_closed(wired, monkeypatch, status):
    """A dead IMS order (cancelled / voided / refunded on the IMS side, the
    Shopify body stating no cancel) is never re-checked: no MISMATCH and no
    P1 task on an order nobody will ship."""
    payload, order, task_repo = _cod_booked(wired, monkeypatch, 7123)
    wired["orders"].update_one({"order_id": order["order_id"]}, {"$set": {"status": status}})
    order = _edit(wired, payload, "600.00", minute=1)
    assert order["shopify_totals_check"]["status"] == "MATCH"
    assert order["shopify_totals_check"]["shopify_total"] == 1098.0
    assert not _mismatch_tasks(task_repo, order)


def test_a_body_without_current_total_keeps_the_stored_mismatch(wired, monkeypatch):
    """A replayed / trimmed orders/updated body with no current_total_price
    is UNCHECKED and never overwrites a stored MISMATCH: the COD gate keeps
    refusing the old, higher IMS total."""
    from fastapi import HTTPException

    from api.services.delivery_gate import cod_collectable

    payload, order, task_repo = _cod_booked(wired, monkeypatch, 7124)
    _edit(wired, payload, "600.00", minute=1)
    body = {**payload, "updated_at": "2026-11-01T10:02:00+05:30"}
    body.pop("current_total_price")
    online_order_mapper.map_shopify_order(body, wired["db"], topic="orders/updated")
    order = wired["orders"].find_one({"shopify_order_id": str(payload["id"])})
    check = order["shopify_totals_check"]
    assert check["status"] == "MISMATCH"
    assert check["shopify_total"] == 600.0
    with pytest.raises(HTTPException) as exc:
        cod_collectable(order)
    assert exc.value.detail["code"] == "COD_ABOVE_SHOPIFY_TOTAL"
    assert len(_mismatch_tasks(task_repo, order)) == 1


_LINE_400 = {"quantity": 1, "restock_type": "cancel", "subtotal": 338.98, "total_tax": 61.02}


def _money_back(amount):
    return [{"kind": "refund", "status": "success", "gateway": "razorpay", "amount": amount}]


def test_a_prepaid_refund_before_dispatch_is_not_a_mismatch(wired, monkeypatch):
    """A prepaid order still to ship: the merchant removes an item on Shopify
    and refunds Rs 400 to the card. Shopify's current_total_price nets the
    refund (Rs 698), but IMS answers that money with a credit note
    (shopify_refund) and never edits grand_total, so the re-check adds the
    money sent back: MATCH, no task."""
    payload, order, task_repo = _cod_booked(wired, monkeypatch, 7125, financial_status="paid")
    assert order["balance_due"] == 0.0
    refund = {"id": 99001, "refund_line_items": [_LINE_400], "refund_shipping_lines": [],
              "order_adjustments": [], "transactions": _money_back("400.00")}
    order = _edit(wired, payload, "698.00", minute=1,
                  financial_status="partially_refunded", refunds=[refund])
    check = order["shopify_totals_check"]
    assert check["status"] == "MATCH"
    assert check["shopify_total"] == 1098.0
    assert check["ims_total"] == 1098.0
    assert not _mismatch_tasks(task_repo, order)


def test_a_prepaid_refund_with_shipping_is_not_a_mismatch(wired, monkeypatch):
    """The refund also gives back the Rs 99 shipping: Shopify's current total
    drops by Rs 499 and the money sent back is Rs 499, so still MATCH."""
    payload, order, task_repo = _cod_booked(wired, monkeypatch, 7127, financial_status="paid")
    refund = {"id": 99003, "refund_line_items": [_LINE_400],
              "refund_shipping_lines": [{"subtotal": 83.90, "total_tax": 15.10}],
              "transactions": _money_back("499.00")}
    order = _edit(wired, payload, "599.00", minute=1,
                  financial_status="partially_refunded", refunds=[refund])
    check = order["shopify_totals_check"]
    assert check["status"] == "MATCH"
    assert check["shopify_total"] == 1098.0
    assert not _mismatch_tasks(task_repo, order)


def test_a_prepaid_shipping_only_refund_is_not_a_mismatch(wired, monkeypatch):
    """Only the Rs 99 shipping is refunded (no refund line): Shopify's current
    total drops to Rs 999 and Rs 99 goes back, which IMS credits on the
    SHIPPING line -- so it is added back, still MATCH, no task."""
    payload, order, task_repo = _cod_booked(wired, monkeypatch, 7131, financial_status="paid")
    refund = {"id": 99007, "refund_line_items": [],
              "refund_shipping_lines": [{"subtotal": 83.90, "total_tax": 15.10}],
              "transactions": _money_back("99.00")}
    order = _edit(wired, payload, "999.00", minute=1,
                  financial_status="partially_refunded", refunds=[refund])
    check = order["shopify_totals_check"]
    assert check["status"] == "MATCH"
    assert check["shopify_total"] == 1098.0
    assert not _mismatch_tasks(task_repo, order)


def test_a_cod_refund_before_dispatch_never_over_collects(wired, monkeypatch):
    """An unpaid COD order: an item is cancelled on Shopify (a refund line,
    no money moved, Shopify's current total Rs 698). Nothing came back to
    add, and IMS's balance_due stays Rs 1,098 (a credit note never lowers
    it), so the check is a MISMATCH and the COD gate refuses to send the
    courier for Rs 1,098 from a buyer who owes Rs 698."""
    from fastapi import HTTPException

    from api.services.delivery_gate import cod_collectable

    payload, order, task_repo = _cod_booked(wired, monkeypatch, 7128)
    refund = {"id": 99004, "refund_line_items": [_LINE_400], "refund_shipping_lines": [],
              "order_adjustments": [], "transactions": []}
    order = _edit(wired, payload, "698.00", minute=1,
                  financial_status="partially_refunded", refunds=[refund])
    check = order["shopify_totals_check"]
    assert check["status"] == "MISMATCH"
    assert check["shopify_total"] == 698.0
    assert order["balance_due"] == 1098.0
    with pytest.raises(HTTPException) as exc:
        cod_collectable(order)
    assert exc.value.detail["code"] == "COD_ABOVE_SHOPIFY_TOTAL"
    assert len(_mismatch_tasks(task_repo, order)) == 1


def test_an_edit_after_a_refund_still_mismatches(wired, monkeypatch):
    """The add-back covers only the refunded money: an edit on top of a
    Rs 400 card refund that lowers the total by another Rs 100 still flags."""
    payload, order, task_repo = _cod_booked(wired, monkeypatch, 7126, financial_status="paid")
    refund = {"id": 99002, "refund_line_items": [_LINE_400],
              "transactions": _money_back("400.00")}
    order = _edit(wired, payload, "598.00", minute=1,
                  financial_status="partially_refunded", refunds=[refund])
    check = order["shopify_totals_check"]
    assert check["status"] == "MISMATCH"
    assert check["difference"] == -100.0
    assert len(_mismatch_tasks(task_repo, order)) == 1


@pytest.mark.parametrize("topic", ["orders/updated", "orders/create"])
def test_an_order_first_seen_after_an_edit_books_a_mismatch(wired, monkeypatch, topic):
    """The create webhook was missed: the order is first booked from an edited
    body -- an orders/updated delivery, or the hourly missed-order pull, which
    books it as orders/create. Ingest bills Shopify's original quantities, so
    the invoice is Rs 1,098 while the buyer now owes Rs 600: a MISMATCH, one
    task, and the COD gate refuses the old balance."""
    import api.dependencies as deps
    from fastapi import HTTPException

    from api.services.delivery_gate import cod_collectable

    task_repo = _FakeTaskRepo()
    monkeypatch.setattr(deps, "get_task_repository", lambda: task_repo)
    monkeypatch.setattr(deps, "get_customer_repository", lambda: None)
    body = {
        **_charged(7127, total="1098.00", shipping=[{"title": "Standard", "price": "99.00"}]),
        "financial_status": "pending",
        "current_total_price": "600.00",
        "updated_at": "2026-11-01T10:01:00+05:30",
    }
    online_order_mapper.map_shopify_order(body, wired["db"], topic=topic)
    order = wired["orders"].find_one({"shopify_order_id": "7127"})
    assert order["grand_total"] == 1098.0
    check = order["shopify_totals_check"]
    assert check["status"] == "MISMATCH"
    assert check["shopify_total"] == 600.0
    with pytest.raises(HTTPException) as exc:
        cod_collectable(order)
    assert exc.value.detail["code"] == "COD_ABOVE_SHOPIFY_TOTAL"
    assert len(_mismatch_tasks(task_repo, order)) == 1


@pytest.mark.parametrize("topic", ["orders/updated", "orders/create"])
def test_an_order_first_seen_after_an_edit_and_its_refund_books_a_mismatch(wired, monkeypatch, topic):
    """A prepaid Rs 1,098 order is edited down to Rs 600 on Shopify and the
    Rs 498 'refund owed' paid back, before IMS ever saw it. That refund has no
    line (the item was edited out), so IMS answers it with no credit note
    (shopify_refund files a MONEY_ONLY review row), and the invoice stays at
    Shopify's original Rs 1,098. Adding that money back would read Rs 1,098 =
    Rs 1,098; it is not added back, so the edit books a MISMATCH and a task."""
    import api.dependencies as deps

    task_repo = _FakeTaskRepo()
    monkeypatch.setattr(deps, "get_task_repository", lambda: task_repo)
    monkeypatch.setattr(deps, "get_customer_repository", lambda: None)
    body = {
        **_charged(7129, total="1098.00", shipping=[{"title": "Standard", "price": "99.00"}]),
        "financial_status": "partially_refunded",
        "current_total_price": "600.00",
        "refunds": [{"id": 99011, "refund_line_items": [], "refund_shipping_lines": [],
                     "order_adjustments": [], "transactions": _money_back("498.00")}],
        "updated_at": "2026-11-01T10:01:00+05:30",
    }
    online_order_mapper.map_shopify_order(body, wired["db"], topic=topic)
    order = wired["orders"].find_one({"shopify_order_id": "7129"})
    assert order["grand_total"] == 1098.0
    check = order["shopify_totals_check"]
    assert check["status"] == "MISMATCH"
    assert check["shopify_total"] == 600.0
    assert len(_mismatch_tasks(task_repo, order)) == 1


def test_a_goodwill_refund_is_not_read_as_an_edit(wired, monkeypatch):
    """A Rs 100 goodwill refund (no line) on an unedited prepaid order:
    Shopify's current total is still Rs 1,098 (it is net payment, not a lower
    total), so nothing is added back and the re-check stays MATCH, no task."""
    payload, order, task_repo = _cod_booked(wired, monkeypatch, 7130, financial_status="paid")
    refund = {"id": 99012, "refund_line_items": [], "transactions": _money_back("100.00")}
    order = _edit(wired, payload, "1098.00", minute=1,
                  financial_status="partially_refunded", refunds=[refund])
    assert order["shopify_totals_check"]["status"] == "MATCH"
    assert not _mismatch_tasks(task_repo, order)


@pytest.mark.parametrize("topic", ["orders/cancelled", "orders/create"])
def test_an_order_first_seen_already_cancelled_raises_no_mismatch_task(wired, monkeypatch, topic):
    """A COD order cancelled on Shopify before IMS saw it: the cancel restocks
    every line, so current_total_price is 0.00, and an unpaid order's refund
    moves no money. Never a sale: it is checked on what checkout charged,
    MATCH, and no P1 task -- the same as an order cancelled after booking."""
    import api.dependencies as deps

    task_repo = _FakeTaskRepo()
    monkeypatch.setattr(deps, "get_task_repository", lambda: task_repo)
    monkeypatch.setattr(deps, "get_customer_repository", lambda: None)
    body = {
        **_charged(7128, total="1098.00", shipping=[{"title": "Standard", "price": "99.00"}]),
        "financial_status": "voided",
        "cancelled_at": "2026-11-01T10:01:00+05:30",
        "current_total_price": "0.00",
        "refunds": [{"id": 99010, "transactions": []}],
        "updated_at": "2026-11-01T10:01:00+05:30",
    }
    online_order_mapper.map_shopify_order(body, wired["db"], topic=topic)
    order = wired["orders"].find_one({"shopify_order_id": "7128"})
    assert order["shopify_totals_check"]["status"] == "MATCH"
    assert not _mismatch_tasks(task_repo, order)
