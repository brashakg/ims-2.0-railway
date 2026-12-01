"""
IMS 2.0 — Loyalty engine tests
================================
Coverage:
  * earn calc — flat rate
  * earn calc — category multiplier
  * earn calc — tier multiplier
  * earn under min_order_for_earn -> no points
  * idempotent earn on (customer, order)
  * redeem deducts balance + writes ledger
  * redeem below min_redeem_points -> 400
  * redeem more than balance -> 400
  * redeem cap by max_redeem_pct_of_order
  * adjust: SUPERADMIN credit + non-admin 403
  * tier promotion crossing 1000 -> SILVER
  * settings update: SUPERADMIN-only
  * ledger pagination + sort desc
  * expire sweep deducts balance
  * order-create hook fires earn
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


# ============================================================================
# Fakes
# ============================================================================


def _doc_matches(doc, filter):
    if not filter:
        return True
    for k, expected in filter.items():
        actual = doc.get(k)
        if isinstance(expected, dict):
            for op, op_val in expected.items():
                if op == "$gte" and not (actual is not None and actual >= op_val):
                    return False
                if op == "$lte" and not (actual is not None and actual <= op_val):
                    return False
                if op == "$ne" and (actual == op_val or (isinstance(actual, list) and op_val in actual)):
                    return False
                if op == "$gt" and not (actual is not None and actual > op_val):
                    return False
                if op == "$lt" and not (actual is not None and actual < op_val):
                    return False
        else:
            if actual != expected:
                return False
    return True


class _FakeCursor:
    def __init__(self, docs):
        self._docs = list(docs)
        self._sort = None
        self._skip = 0
        self._limit = None

    def sort(self, keys):
        self._sort = keys
        return self

    def skip(self, n):
        self._skip = int(n or 0)
        return self

    def limit(self, n):
        self._limit = int(n or 0) or None
        return self

    def _materialize(self):
        out = list(self._docs)
        if self._sort:
            for key, direction in reversed(self._sort):
                out.sort(
                    key=lambda d, k=key: (d.get(k) is None, d.get(k)),
                    reverse=(direction == -1),
                )
        if self._skip:
            out = out[self._skip:]
        if self._limit:
            out = out[: self._limit]
        return out

    def __iter__(self):
        return iter(self._materialize())


class FakeCollection:
    def __init__(self):
        self.docs = []

    def insert_one(self, doc):
        self.docs.append(dict(doc))
        return type("R", (), {"inserted_id": doc.get("_id")})()

    def find_one(self, filter=None, projection=None):
        if not filter:
            return self.docs[0] if self.docs else None
        for d in self.docs:
            if _doc_matches(d, filter):
                return d
        return None

    def find(self, filter=None, projection=None):
        return _FakeCursor(d for d in self.docs if _doc_matches(d, filter))

    def count_documents(self, filter=None):
        return sum(1 for d in self.docs if _doc_matches(d, filter))

    def _apply_update(self, d, update):
        set_block = (update or {}).get("$set", {}) or {}
        inc_block = (update or {}).get("$inc", {}) or {}
        push_block = (update or {}).get("$push", {}) or {}
        d.update(set_block)
        for k, v in inc_block.items():
            d[k] = (d.get(k) or 0) + v
        for k, v in push_block.items():
            arr = d.get(k)
            if not isinstance(arr, list):
                arr = []
            arr.append(v)
            d[k] = arr
        # Mongo semantics: the exactly-once balance move records its id here.
        for k, v in ((update or {}).get("$addToSet") or {}).items():
            arr = d.get(k) if isinstance(d.get(k), list) else []
            if v not in arr:
                arr.append(v)
            d[k] = arr

    def update_one(self, filter, update):
        modified = 0
        for d in self.docs:
            if _doc_matches(d, filter):
                self._apply_update(d, update)
                modified += 1
                break
        return type("R", (), {"modified_count": modified, "matched_count": modified})()

    def find_one_and_update(self, filter, update, return_document=None, **_kw):
        """Atomic match-then-modify on the first matching doc, mirroring Mongo's
        per-document atomicity. Returns the post-update doc when return_document
        is truthy (ReturnDocument.AFTER == True), else the pre-update doc; None
        when nothing matches -- exactly what the guarded
        balance_points >= points filter relies on to reject an overspend."""
        for d in self.docs:
            if _doc_matches(d, filter):
                before = dict(d)
                self._apply_update(d, update)
                return dict(d) if return_document else before
        return None


class FakeDB:
    is_connected = True

    def __init__(self):
        self._collections = {}

    def get_collection(self, name):
        if name not in self._collections:
            self._collections[name] = FakeCollection()
        return self._collections[name]

    def __getattr__(self, name):
        return self.get_collection(name)


class FakeOrderRepo:
    """Minimal stand-in for OrderRepository: POST /loyalty/earn derives its
    rupee basis from the order (grand_total - tax_amount), so tests must seed
    the order a customer earned against."""

    def __init__(self):
        self._orders = {}

    def seed(
        self,
        order_id,
        customer_id,
        grand_total,
        tax_amount=0.0,
        items=None,
        cart_discount_percent=0.0,
    ):
        self._orders[order_id] = {
            "order_id": order_id,
            "customer_id": customer_id,
            "grand_total": float(grand_total),
            "tax_amount": float(tax_amount),
            "items": items,
            "cart_discount_percent": float(cart_discount_percent),
        }

    def find_by_id(self, order_id):
        return self._orders.get(order_id)

    read_or_raise = find_by_id


# ============================================================================
# Fixture
# ============================================================================


@pytest.fixture
def patched_loyalty(monkeypatch):
    """Wire fake DB + repos into the loyalty router."""
    fake_db = FakeDB()

    from api.routers import loyalty as loyalty_module
    from database.repositories.loyalty_repository import (
        LoyaltyAccountRepository,
        LoyaltySettingsRepository,
        LoyaltyTransactionRepository,
    )
    from database.repositories.audit_repository import AuditRepository

    accounts = LoyaltyAccountRepository(fake_db.get_collection("loyalty_accounts"))
    txns = LoyaltyTransactionRepository(
        fake_db.get_collection("loyalty_transactions")
    )
    settings = LoyaltySettingsRepository(
        fake_db.get_collection("loyalty_settings")
    )
    audit = AuditRepository(fake_db.get_collection("audit_logs"))

    orders = FakeOrderRepo()

    monkeypatch.setattr(loyalty_module, "get_loyalty_account_repository", lambda: accounts)
    monkeypatch.setattr(loyalty_module, "get_loyalty_transaction_repository", lambda: txns)
    monkeypatch.setattr(loyalty_module, "get_loyalty_settings_repository", lambda: settings)
    monkeypatch.setattr(loyalty_module, "get_audit_repository", lambda: audit)
    monkeypatch.setattr(loyalty_module, "get_order_repository", lambda: orders)

    return {
        "db": fake_db,
        "accounts": accounts,
        "txns": txns,
        "settings": settings,
        "audit": audit,
        "orders": orders,
    }


# ============================================================================
# Earn calc — pure engine (no client needed for these)
# ============================================================================


def test_earn_calc_flat_rate():
    """Without items -> rupee_value × points_per_rupee × tier_multiplier."""
    from api.services.loyalty_engine import calc_earn_points
    from database.repositories.loyalty_repository import DEFAULT_SETTINGS

    out = calc_earn_points(10000.0, [], "BRONZE", DEFAULT_SETTINGS)
    # 10000 × 0.01 × 1.0 (BRONZE) = 100
    assert out["points"] == 100
    assert out["tier_at_earn"] == "BRONZE"


def test_earn_calc_category_multiplier_compounds():
    """LENS line earns 1.5x, FRAME line earns 1.0x; both flow through."""
    from api.services.loyalty_engine import calc_earn_points
    from database.repositories.loyalty_repository import DEFAULT_SETTINGS

    items = [
        {"category": "LENS", "item_total": 5000},
        {"category": "FRAME", "item_total": 5000},
    ]
    out = calc_earn_points(10000.0, items, "BRONZE", DEFAULT_SETTINGS)
    # weighted = 5000*1.5 + 5000*1.0 = 12500. Points = 12500 * 0.01 * 1.0 = 125
    assert out["points"] == 125


def test_earn_calc_tier_multiplier_increases_earn():
    """Same order earns more for GOLD (1.25x) than BRONZE (1.0x)."""
    from api.services.loyalty_engine import calc_earn_points
    from database.repositories.loyalty_repository import DEFAULT_SETTINGS

    bronze = calc_earn_points(10000.0, [], "BRONZE", DEFAULT_SETTINGS)
    gold = calc_earn_points(10000.0, [], "GOLD", DEFAULT_SETTINGS)
    assert gold["points"] > bronze["points"]
    assert gold["points"] == int(10000.0 * 0.01 * 1.25)  # 125


def test_earn_below_min_order_returns_zero():
    """Order under min_order_for_earn → no points awarded."""
    from api.services.loyalty_engine import calc_earn_points
    from database.repositories.loyalty_repository import DEFAULT_SETTINGS

    settings = {**DEFAULT_SETTINGS, "min_order_for_earn": 5000.0}
    out = calc_earn_points(1000.0, [], "BRONZE", settings)
    assert out["points"] == 0
    assert out["skipped_reason"] == "below_min_order"


# ============================================================================
# Earn endpoint
# ============================================================================


def test_earn_endpoint_writes_ledger_and_account(client, auth_headers, patched_loyalty):
    patched_loyalty["orders"].seed("ORD-1", "cust-1", 10000.0)
    resp = client.post(
        "/api/v1/loyalty/earn",
        json={"customer_id": "cust-1", "order_id": "ORD-1", "rupee_value": 10000.0},
        headers=auth_headers,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["awarded"] == 100  # 1% flat earn for BRONZE
    # Account row created
    acct = patched_loyalty["accounts"].find_by_id("cust-1")
    assert acct is not None
    assert acct["balance_points"] == 100
    assert acct["lifetime_earned"] == 100
    assert acct["tier"] == "BRONZE"
    # Ledger row written
    ledger = patched_loyalty["txns"].find_for_customer("cust-1")
    assert len(ledger) == 1
    assert ledger[0]["type"] == "EARN"
    assert ledger[0]["points"] == 100
    assert ledger[0]["order_id"] == "ORD-1"


def test_earn_idempotent_on_same_order(client, auth_headers, patched_loyalty):
    """Same (customer, order) → only one EARN row."""
    patched_loyalty["orders"].seed("ORD-2", "cust-2", 10000.0)
    payload = {"customer_id": "cust-2", "order_id": "ORD-2", "rupee_value": 10000.0}
    r1 = client.post("/api/v1/loyalty/earn", json=payload, headers=auth_headers)
    r2 = client.post("/api/v1/loyalty/earn", json=payload, headers=auth_headers)
    assert r1.status_code == 200 and r2.status_code == 200
    assert r2.json().get("deduped") is True

    acct = patched_loyalty["accounts"].find_by_id("cust-2")
    assert acct["balance_points"] == 100  # only one credit


# ============================================================================
# Redeem
# ============================================================================


def test_redeem_deducts_and_returns_rupee_value(client, auth_headers, patched_loyalty):
    # Seed an account with 500 points
    patched_loyalty["orders"].seed("ORD-3a", "cust-3", 50000.0)
    client.post(
        "/api/v1/loyalty/earn",
        json={"customer_id": "cust-3", "order_id": "ORD-3a", "rupee_value": 50000.0},
        headers=auth_headers,
    )
    acct = patched_loyalty["accounts"].find_by_id("cust-3")
    assert acct["balance_points"] == 500

    # Redeem 200 against an order of 5000 → 1 rupee per point → ₹200 (50% cap = 2500)
    resp = client.post(
        "/api/v1/loyalty/redeem",
        json={"customer_id": "cust-3", "points": 200, "order_value": 5000.0},
        headers=auth_headers,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["redeemed_points"] == 200
    assert body["rupee_value"] == 200.0
    assert body["was_capped"] is False
    acct = patched_loyalty["accounts"].find_by_id("cust-3")
    assert acct["balance_points"] == 300
    assert acct["lifetime_redeemed"] == 200


def test_redeem_below_min_returns_400(client, auth_headers, patched_loyalty):
    patched_loyalty["orders"].seed("ORD-4", "cust-4", 50000.0)
    client.post(
        "/api/v1/loyalty/earn",
        json={"customer_id": "cust-4", "order_id": "ORD-4", "rupee_value": 50000.0},
        headers=auth_headers,
    )
    resp = client.post(
        "/api/v1/loyalty/redeem",
        json={"customer_id": "cust-4", "points": 50, "order_value": 5000.0},
        headers=auth_headers,
    )
    assert resp.status_code == 400


def test_redeem_more_than_balance_returns_400(client, auth_headers, patched_loyalty):
    patched_loyalty["orders"].seed("ORD-5", "cust-5", 10000.0)
    client.post(
        "/api/v1/loyalty/earn",
        json={"customer_id": "cust-5", "order_id": "ORD-5", "rupee_value": 10000.0},
        headers=auth_headers,
    )
    resp = client.post(
        "/api/v1/loyalty/redeem",
        json={"customer_id": "cust-5", "points": 500, "order_value": 5000.0},
        headers=auth_headers,
    )
    assert resp.status_code == 400


def test_redeem_capped_by_max_pct_of_order(client, auth_headers, patched_loyalty):
    """Order 1000, max_redeem_pct=50 → max ₹500 → caps points to 500.
    But customer only has 1000 points to spend; we ask for all 1000 → cap to 500."""
    # Earn 1000 points (₹100k order)
    patched_loyalty["orders"].seed("ORD-6a", "cust-6", 100000.0)
    client.post(
        "/api/v1/loyalty/earn",
        json={"customer_id": "cust-6", "order_id": "ORD-6a", "rupee_value": 100000.0},
        headers=auth_headers,
    )
    acct = patched_loyalty["accounts"].find_by_id("cust-6")
    assert acct["balance_points"] == 1000

    # Redeem all 1000 against order of ₹1000 → cap = 50% × 1000 = 500
    resp = client.post(
        "/api/v1/loyalty/redeem",
        json={"customer_id": "cust-6", "points": 1000, "order_value": 1000.0},
        headers=auth_headers,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["was_capped"] is True
    assert body["redeemed_points"] == 500
    assert body["rupee_value"] == 500.0


# ============================================================================
# Over-redeem guard (security): redemption bounded by the order it discounts
# ============================================================================


def _seed_balance(patched_loyalty, client, auth_headers, customer_id, points):
    """Earn `points` for `customer_id` (1 pt / Rs 100 flat) so the account has a
    balance to redeem against."""
    rupees = points * 100.0
    patched_loyalty["orders"].seed(f"EARN-{customer_id}", customer_id, rupees)
    client.post(
        "/api/v1/loyalty/earn",
        json={"customer_id": customer_id, "order_id": f"EARN-{customer_id}",
              "rupee_value": rupees},
        headers=auth_headers,
    )


def test_redeem_exceeding_order_value_rejected(client, auth_headers, patched_loyalty):
    """A redemption whose rupee value exceeds the order's grand_total is rejected
    -- points cannot be worth more than the order they discount.

    This targets the ACTUAL hole: with max_redeem_pct_of_order=100 (percentage
    cap disabled), calc_redeem would NOT bound the rupee value by the order, so
    the unconditional order-value hard-cap is the guard under test. Order is
    Rs 150 but the customer tries to redeem 500 points (= Rs 500)."""
    # Disable the percentage cap so only the hard order-value cap can catch this.
    client.put(
        "/api/v1/loyalty/settings",
        json={"max_redeem_pct_of_order": 100},
        headers=auth_headers,
    )
    _seed_balance(patched_loyalty, client, auth_headers, "cust-over", 500)
    acct = patched_loyalty["accounts"].find_by_id("cust-over")
    assert acct["balance_points"] == 500
    # A small order (grand_total 150) resolved via order_id -> ceiling Rs 150.
    patched_loyalty["orders"].seed("ORD-SMALL", "cust-over", 150.0)
    resp = client.post(
        "/api/v1/loyalty/redeem",
        json={"customer_id": "cust-over", "order_id": "ORD-SMALL", "points": 500},
        headers=auth_headers,
    )
    assert resp.status_code == 400, resp.text
    assert "exceeds_order_value" in resp.text
    # Balance untouched -- no debit on a rejected over-redeem.
    acct = patched_loyalty["accounts"].find_by_id("cust-over")
    assert acct["balance_points"] == 500
    assert acct.get("lifetime_redeemed", 0) == 0


def test_redeem_within_order_value_ok_via_order_id(
    client, auth_headers, patched_loyalty
):
    """A normal redeem within the order's value succeeds and debits the balance.
    Order grand_total 5000; redeem 200 points (= Rs 200) -> OK."""
    _seed_balance(patched_loyalty, client, auth_headers, "cust-ok", 500)
    patched_loyalty["orders"].seed("ORD-BIG", "cust-ok", 5000.0)
    resp = client.post(
        "/api/v1/loyalty/redeem",
        json={"customer_id": "cust-ok", "order_id": "ORD-BIG", "points": 200},
        headers=auth_headers,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["redeemed_points"] == 200
    assert body["rupee_value"] == 200.0
    acct = patched_loyalty["accounts"].find_by_id("cust-ok")
    assert acct["balance_points"] == 300


def test_redeem_standalone_without_order_link_allowed(
    client, auth_headers, patched_loyalty
):
    """Owner decision: a STANDALONE redeem (no order_id / order_value) is ALLOWED
    (goodwill/manual) and stays bounded only by the point balance -- it is NOT
    rejected. The order-value cap applies only when an order is attached."""
    _seed_balance(patched_loyalty, client, auth_headers, "cust-nolink", 500)
    resp = client.post(
        "/api/v1/loyalty/redeem",
        json={"customer_id": "cust-nolink", "points": 200},
        headers=auth_headers,
    )
    assert resp.status_code == 200, resp.text
    acct = patched_loyalty["accounts"].find_by_id("cust-nolink")
    assert acct["balance_points"] == 300  # 200 debited, bounded by balance


def test_redeem_order_for_other_customer_rejected(
    client, auth_headers, patched_loyalty
):
    """order_id must belong to the redeeming customer -- a cross-customer order
    reference is rejected (mirrors the earn guard)."""
    _seed_balance(patched_loyalty, client, auth_headers, "cust-a", 500)
    patched_loyalty["orders"].seed("ORD-OTHER", "cust-b", 5000.0)
    resp = client.post(
        "/api/v1/loyalty/redeem",
        json={"customer_id": "cust-a", "order_id": "ORD-OTHER", "points": 200},
        headers=auth_headers,
    )
    assert resp.status_code == 400, resp.text
    acct = patched_loyalty["accounts"].find_by_id("cust-a")
    assert acct["balance_points"] == 500


# ============================================================================
# Adjust
# ============================================================================


def test_adjust_superadmin_can_credit(client, auth_headers, patched_loyalty):
    resp = client.post(
        "/api/v1/loyalty/adjust",
        json={"customer_id": "cust-adj-1", "points": 250, "reason": "Goodwill credit"},
        headers=auth_headers,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["delta"] == 250
    acct = patched_loyalty["accounts"].find_by_id("cust-adj-1")
    assert acct["balance_points"] == 250
    assert acct["lifetime_earned"] == 250


def test_adjust_non_admin_blocked(client, staff_headers, patched_loyalty):
    resp = client.post(
        "/api/v1/loyalty/adjust",
        json={"customer_id": "cust-adj-2", "points": 100, "reason": "Trying"},
        headers=staff_headers,
    )
    assert resp.status_code == 403


# ============================================================================
# Tier promotion
# ============================================================================


def test_tier_promotion_crossing_1000_promotes_to_silver(
    client, auth_headers, patched_loyalty
):
    """Earn enough to cross 1000 lifetime_earned → tier flips to SILVER."""
    patched_loyalty["orders"].seed("ORD-T1", "cust-tier-1", 99900.0)
    patched_loyalty["orders"].seed("ORD-T2", "cust-tier-1", 1000.0)
    # First earn: 999 points worth (rupee_value 99,900 at 1% → 999)
    client.post(
        "/api/v1/loyalty/earn",
        json={"customer_id": "cust-tier-1", "order_id": "ORD-T1", "rupee_value": 99900.0},
        headers=auth_headers,
    )
    acct = patched_loyalty["accounts"].find_by_id("cust-tier-1")
    assert acct["tier"] == "BRONZE"
    assert acct["lifetime_earned"] == 999

    # Crossing earn: rupee_value 1000 at 1% → 10 points ⇒ lifetime 1009
    client.post(
        "/api/v1/loyalty/earn",
        json={"customer_id": "cust-tier-1", "order_id": "ORD-T2", "rupee_value": 1000.0},
        headers=auth_headers,
    )
    acct = patched_loyalty["accounts"].find_by_id("cust-tier-1")
    assert acct["lifetime_earned"] == 1009
    assert acct["tier"] == "SILVER"


# ============================================================================
# Expiry sweep
# ============================================================================


def test_expire_sweep_deducts_balance(client, auth_headers, patched_loyalty):
    """An EARN row past expires_at gets a balancing EXPIRE row + balance falls."""
    # Earn 100 points
    patched_loyalty["orders"].seed("ORD-EXP", "cust-exp", 10000.0)
    client.post(
        "/api/v1/loyalty/earn",
        json={"customer_id": "cust-exp", "order_id": "ORD-EXP", "rupee_value": 10000.0},
        headers=auth_headers,
    )
    acct = patched_loyalty["accounts"].find_by_id("cust-exp")
    assert acct["balance_points"] == 100

    # Force the EARN row to be already-expired
    earn_row = next(
        d for d in patched_loyalty["txns"].collection.docs if d.get("type") == "EARN"
    )
    earn_row["expires_at"] = datetime.now() - timedelta(days=1)

    # Run sweep
    resp = client.post("/api/v1/loyalty/expire", headers=auth_headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["expired_txns"] == 1
    assert body["points_expired"] == 100

    acct = patched_loyalty["accounts"].find_by_id("cust-exp")
    assert acct["balance_points"] == 0

    # An EXPIRE row was written
    expires = [
        d for d in patched_loyalty["txns"].collection.docs if d.get("type") == "EXPIRE"
    ]
    assert len(expires) == 1
    assert expires[0]["points"] == 100


# ============================================================================
# Settings
# ============================================================================


def test_settings_update_superadmin_only(client, auth_headers, staff_headers, patched_loyalty):
    """SUPERADMIN can write; non-admin → 403."""
    # Non-admin blocked
    resp = client.put(
        "/api/v1/loyalty/settings",
        json={"points_per_rupee": 0.05},
        headers=staff_headers,
    )
    assert resp.status_code == 403

    # SUPERADMIN succeeds
    resp = client.put(
        "/api/v1/loyalty/settings",
        json={"points_per_rupee": 0.05},
        headers=auth_headers,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["points_per_rupee"] == 0.05


# ============================================================================
# Ledger pagination
# ============================================================================


def test_ledger_paginated_sorted_desc(client, auth_headers, patched_loyalty):
    """Adjust to write 5 ledger rows, then verify pagination + sort."""
    for i in range(5):
        client.post(
            "/api/v1/loyalty/adjust",
            json={
                "customer_id": "cust-led",
                "points": 50,
                "reason": f"Manual #{i}",
            },
            headers=auth_headers,
        )
        # Force distinct created_at values so the sort is deterministic
        rows = patched_loyalty["txns"].find_for_customer("cust-led", limit=10)
        if rows:
            rows[0]["created_at"] = datetime.now() + timedelta(seconds=i)

    resp = client.get(
        "/api/v1/loyalty/account/cust-led/ledger?limit=2&skip=0",
        headers=auth_headers,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["total"] == 5
    assert len(body["items"]) == 2

    resp2 = client.get(
        "/api/v1/loyalty/account/cust-led/ledger?limit=2&skip=2",
        headers=auth_headers,
    )
    assert resp2.status_code == 200
    body2 = resp2.json()
    assert len(body2["items"]) == 2
    # Ensure desc sort: page-1 first row.created_at >= page-2 first row.created_at
    if (
        body["items"][0].get("created_at")
        and body2["items"][0].get("created_at")
    ):
        assert body["items"][0]["created_at"] >= body2["items"][0]["created_at"]


# ============================================================================
# GET account snapshot
# ============================================================================


def test_account_snapshot_returns_recent_txns(client, auth_headers, patched_loyalty):
    """Account fetch returns balance + last 20 txns + settings."""
    patched_loyalty["orders"].seed("ORD-SNAP", "cust-snap", 10000.0)
    client.post(
        "/api/v1/loyalty/earn",
        json={"customer_id": "cust-snap", "order_id": "ORD-SNAP", "rupee_value": 10000.0},
        headers=auth_headers,
    )
    resp = client.get("/api/v1/loyalty/account/cust-snap", headers=auth_headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["account"]["balance_points"] == 100
    assert body["account"]["tier"] == "BRONZE"
    assert len(body["recent_transactions"]) == 1
    assert body["recent_transactions"][0]["type"] == "EARN"
    # settings echo
    assert body["settings"]["points_per_rupee"] == 0.01


# ============================================================================
# Category canonicalisation (plural settings keys vs canonical order items)
# ============================================================================
# Products store canonical singular categories (SUNGLASS, OPTICAL_LENS, ...)
# while the settings screen historically offered plural keys (SUNGLASSES,
# RX_LENSES, ...). These tests pin that a rule configured either way matches
# a real order line -- the original bug was a plural-keyed config silently
# earning at 1.0x for every canonical item.


def test_default_category_multiplier_keys_are_canonical():
    """DEFAULT_SETTINGS must only use canonical product-master keys."""
    from api.services.product_master import resolve_category
    from database.repositories.loyalty_repository import DEFAULT_SETTINGS

    for key in DEFAULT_SETTINGS["category_multipliers"]:
        assert resolve_category(key) == key, f"non-canonical default key: {key}"


def test_earn_calc_plural_config_matches_canonical_sunglass_item():
    """A multiplier stored under SUNGLASSES applies to a SUNGLASS line."""
    from api.services.loyalty_engine import calc_earn_points

    settings = {
        "enabled": True,
        "points_per_rupee": 0.01,
        "category_multipliers": {"SUNGLASSES": 2.0},
        "tier_multipliers": {"BRONZE": 1.0},
    }
    items = [{"category": "SUNGLASS", "item_total": 10000}]
    out = calc_earn_points(10000.0, items, "BRONZE", settings)
    # 10000 x 2.0 (SUNGLASSES rule) x 0.01 = 200 -- NOT the 100 a silent
    # non-match would produce.
    assert out["points"] == 200


def test_earn_calc_rx_lenses_config_matches_lens_item_type():
    """RX_LENSES config matches both OPTICAL_LENS category and LENS item_type."""
    from api.services.loyalty_engine import category_multiplier

    settings = {"category_multipliers": {"RX_LENSES": 1.5}}
    assert category_multiplier("OPTICAL_LENS", settings) == 1.5
    assert category_multiplier("LENS", settings) == 1.5
    # And the reverse: canonical config, plural/alias item spelling.
    settings2 = {"category_multipliers": {"OPTICAL_LENS": 1.5}}
    assert category_multiplier("RX_LENSES", settings2) == 1.5
    # Unknown category still falls back to 1.0.
    assert category_multiplier("GIFT_CARD", settings) == 1.0


def test_settings_get_collapses_plural_doc_key_over_default():
    """A stored SUNGLASSES value must override the default SUNGLASS value,
    and the merged dict must expose ONLY the canonical key."""
    from database.repositories.loyalty_repository import LoyaltySettingsRepository

    coll = FakeCollection()
    coll.insert_one(
        {"_id": "loyalty_settings", "category_multipliers": {"SUNGLASSES": 2.0}}
    )
    repo = LoyaltySettingsRepository(coll)
    mults = repo.get()["category_multipliers"]
    assert mults["SUNGLASS"] == 2.0  # doc beats the 0.5 default
    assert "SUNGLASSES" not in mults


def test_sunglass_item_earns_with_multiplier_saved_from_settings_screen(
    client, auth_headers, patched_loyalty
):
    """Regression (full loop): save a SUNGLASSES multiplier exactly the way the
    old settings screen did, then earn on a canonical SUNGLASS order item --
    the multiplier must actually apply."""
    resp = client.put(
        "/api/v1/loyalty/settings",
        json={"category_multipliers": {"SUNGLASSES": 2.0, "RX_LENSES": 1.8}},
        headers=auth_headers,
    )
    assert resp.status_code == 200, resp.text
    mults = resp.json()["category_multipliers"]
    # Stored + echoed canonical.
    assert mults["SUNGLASS"] == 2.0
    assert mults["OPTICAL_LENS"] == 1.8
    assert "SUNGLASSES" not in mults and "RX_LENSES" not in mults

    # Lines live on the ORDER: POST /earn ignores client items by design
    # (owner rule 2026-08-30 — client lines could hide discounts/offers).
    patched_loyalty["orders"].seed(
        "ORD-SG",
        "cust-sg",
        10000.0,
        items=[{"category": "SUNGLASS", "item_total": 10000}],
    )
    resp = client.post(
        "/api/v1/loyalty/earn",
        json={"customer_id": "cust-sg", "order_id": "ORD-SG"},
        headers=auth_headers,
    )
    assert resp.status_code == 200, resp.text
    # 10000 x 2.0 x 0.01 x 1.0 (BRONZE) = 200. The pre-fix engine silently
    # earned 100 here (multiplier never matched).
    assert resp.json()["awarded"] == 200


# ============================================================================
# Owner hard rule 2026-08-30: no earn on >=5% discount or any applied offer.
# Discriminating power: every test below awards points if the gate in
# calc_earn_points is reverted.
# ============================================================================


def test_earn_line_at_5pct_discount_earns_zero_for_that_line():
    from api.services.loyalty_engine import calc_earn_points
    from database.repositories.loyalty_repository import DEFAULT_SETTINGS

    items = [
        {"category": "FRAME", "item_total": 5000, "discount_percent": 5},
        {"category": "FRAME", "item_total": 5000},
    ]
    out = calc_earn_points(10000.0, items, "BRONZE", DEFAULT_SETTINGS)
    # Only the clean line earns: 5000 * 1.0 * 0.01 = 50
    assert out["points"] == 50
    assert out["ineligible_lines"] == 1


def test_earn_line_under_5pct_discount_still_earns():
    from api.services.loyalty_engine import calc_earn_points
    from database.repositories.loyalty_repository import DEFAULT_SETTINGS

    items = [
        {"category": "FRAME", "item_total": 5000, "discount_percent": 4.99},
        {"category": "FRAME", "item_total": 5000},
    ]
    out = calc_earn_points(10000.0, items, "BRONZE", DEFAULT_SETTINGS)
    assert out["points"] == 100
    assert out["ineligible_lines"] == 0


def test_earn_promo_line_earns_zero():
    """An applied offer (promo engine stamp) zeroes that line's earn."""
    from api.services.loyalty_engine import calc_earn_points
    from database.repositories.loyalty_repository import DEFAULT_SETTINGS

    items = [
        {"category": "FRAME", "item_total": 5000, "promo_discount_amount": 250.0},
        {"category": "FRAME", "item_total": 5000},
    ]
    out = calc_earn_points(10000.0, items, "BRONZE", DEFAULT_SETTINGS)
    assert out["points"] == 50
    assert out["ineligible_lines"] == 1


def test_earn_bill_discount_at_5pct_zeroes_whole_bill():
    from api.services.loyalty_engine import calc_earn_points
    from database.repositories.loyalty_repository import DEFAULT_SETTINGS

    items = [{"category": "FRAME", "item_total": 9500}]
    out = calc_earn_points(
        9500.0, items, "BRONZE", DEFAULT_SETTINGS, cart_discount_percent=5.0
    )
    assert out["points"] == 0
    assert out["skipped_reason"] == "bill_discount_5pct_or_more"


def test_earn_bill_discount_under_5pct_earns():
    from api.services.loyalty_engine import calc_earn_points
    from database.repositories.loyalty_repository import DEFAULT_SETTINGS

    items = [{"category": "FRAME", "item_total": 9510}]
    out = calc_earn_points(
        9510.0, items, "BRONZE", DEFAULT_SETTINGS, cart_discount_percent=4.9
    )
    assert out["points"] == 95


def test_earn_all_lines_ineligible_names_the_reason():
    from api.services.loyalty_engine import calc_earn_points
    from database.repositories.loyalty_repository import DEFAULT_SETTINGS

    items = [{"category": "FRAME", "item_total": 5000, "discount_percent": 40}]
    out = calc_earn_points(5000.0, items, "BRONZE", DEFAULT_SETTINGS)
    assert out["points"] == 0
    assert out["skipped_reason"] == "discount_5pct_or_offer"


def test_earn_endpoint_ignores_client_items_uses_order_lines(
    client, auth_headers, patched_loyalty
):
    """POST /earn must read per-line data from the ORDER; client items that
    hide the discount cannot mint points (points are money)."""
    patched_loyalty["orders"].seed(
        "ORD-G1",
        "cust-g1",
        10000.0,
        items=[{"category": "FRAME", "item_total": 10000, "discount_percent": 40}],
    )
    resp = client.post(
        "/api/v1/loyalty/earn",
        json={
            "customer_id": "cust-g1",
            "order_id": "ORD-G1",
            "rupee_value": 10000.0,
            # attacker/typo surface: clean-looking client lines
            "items": [{"category": "FRAME", "item_total": 10000}],
        },
        headers=auth_headers,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["awarded"] == 0


def test_earn_endpoint_reads_bill_discount_from_order_doc(
    client, auth_headers, patched_loyalty
):
    patched_loyalty["orders"].seed(
        "ORD-G2",
        "cust-g2",
        9000.0,
        items=[{"category": "FRAME", "item_total": 9000}],
        cart_discount_percent=10.0,
    )
    resp = client.post(
        "/api/v1/loyalty/earn",
        json={"customer_id": "cust-g2", "order_id": "ORD-G2"},
        headers=auth_headers,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["awarded"] == 0


def test_earn_internal_hook_gates_on_cart_discount(patched_loyalty):
    """earn_for_order_internal threads cart_discount_percent to the engine."""
    from api.routers.loyalty import earn_for_order_internal

    out = earn_for_order_internal(
        customer_id="cust-g3",
        order_id="ORD-G3",
        items=[{"category": "FRAME", "item_total": 8000}],
        rupee_value=8000.0,
        cart_discount_percent=7.5,
    )
    assert out["awarded"] == 0
    assert out["skipped_reason"] == "bill_discount_5pct_or_more"


from tests.test_fcostfloor import (  # noqa: F401,E402
    floor_env as floor_env2,
    _seed_product as _seed_product2,
)


# ============================================================================
# Round-2 adversarial fixes: implied-discount stamp, fail-closed parsing,
# and the post-edit earn re-gate. Each fails if its fix is reverted.
# ============================================================================


def test_engine_gates_on_effective_discount_stamp():
    """A typed-below-shelf price (discount_percent 0, effective stamp >=5)
    earns nothing -- the implied-discount bypass is closed."""
    from api.services.loyalty_engine import calc_earn_points
    from database.repositories.loyalty_repository import DEFAULT_SETTINGS

    items = [
        {
            "category": "FRAME",
            "item_total": 9000,
            "discount_percent": 0,
            "effective_discount_percent": 10.0,
        },
        {"category": "FRAME", "item_total": 5000, "effective_discount_percent": 0},
    ]
    out = calc_earn_points(14000.0, items, "BRONZE", DEFAULT_SETTINGS)
    assert out["points"] == 50  # only the clean 5000 line
    assert out["ineligible_lines"] == 1


def test_engine_fails_closed_on_garbage_discount():
    """Unparsable discount values mint NO points (points are money)."""
    from api.services.loyalty_engine import calc_earn_points
    from database.repositories.loyalty_repository import DEFAULT_SETTINGS

    items = [{"category": "FRAME", "item_total": 5000, "discount_percent": "??"}]
    out = calc_earn_points(5000.0, items, "BRONZE", DEFAULT_SETTINGS)
    assert out["points"] == 0


def test_create_door_stamps_effective_discount(client, auth_headers, floor_env2):
    """A unit_price typed 10% under MRP persists effective_discount_percent
    ~10 even though discount_percent is 0 -- the loyalty gate's input."""
    pid = _seed_product2(floor_env2, pid="p-eff1", cost_price=50.0, mrp=200.0)
    r = client.post(
        "/api/v1/orders",
        json={
            "customer_id": "cust-x",
            "items": [
                {
                    "product_id": pid,
                    "product_name": "Floor Frame",
                    "item_type": "FRAME",
                    "category": "FRAME",
                    "quantity": 1,
                    "unit_price": 180.0,
                    "discount_reason": "test: price honored from display",
                }
            ],
        },
        headers=auth_headers,
    )
    assert r.status_code == 201, r.text
    order_id = r.json().get("order_id") or (r.json().get("order") or {}).get("order_id")
    doc = floor_env2["order_repo"].find_by_id(order_id)
    line = doc["items"][0]
    assert line["discount_percent"] == 0
    assert abs(line["effective_discount_percent"] - 10.0) < 0.01


def test_create_door_at_mrp_stamps_zero(client, auth_headers, floor_env2):
    pid = _seed_product2(floor_env2, pid="p-eff2", cost_price=50.0, mrp=200.0)
    r = client.post(
        "/api/v1/orders",
        json={
            "customer_id": "cust-x",
            "items": [
                {
                    "product_id": pid,
                    "product_name": "Floor Frame",
                    "item_type": "FRAME",
                    "category": "FRAME",
                    "quantity": 1,
                    "unit_price": 200.0,
                }
            ],
        },
        headers=auth_headers,
    )
    assert r.status_code == 201, r.text
    order_id = r.json().get("order_id") or (r.json().get("order") or {}).get("order_id")
    doc = floor_env2["order_repo"].find_by_id(order_id)
    assert doc["items"][0]["effective_discount_percent"] == 0


def _seed_earned_order(patched_loyalty, customer_id, order_id, points):
    """Seed an account + an EARN ledger row the way the real earn door does."""
    accounts = patched_loyalty["accounts"]
    txns = patched_loyalty["txns"]
    accounts.find_or_create(customer_id)
    import uuid as _uuid
    from datetime import datetime as _dt

    txns.claim_earn_for_order(
        customer_id,
        order_id,
        {
            "txn_id": str(_uuid.uuid4()),
            "customer_id": customer_id,
            "type": "EARN",
            "points": points,
            "rupee_value": float(points * 100),
            "order_id": order_id,
            "tier_at_earn": "BRONZE",
            "created_at": _dt.now(),
        },
    )
    accounts.adjust_balance(
        customer_id, delta_points=points, delta_lifetime_earned=points
    )


def test_regate_claws_earn_when_edit_raises_discount(patched_loyalty):
    """Superadmin edit pushes the bill discount to 40% -> the create-time
    earn is clawed back in full."""
    from api.routers.loyalty import regate_earn_after_edit

    _seed_earned_order(patched_loyalty, "cust-rg1", "ORD-RG1", 100)
    edited = {
        "order_id": "ORD-RG1",
        "customer_id": "cust-rg1",
        "grand_total": 10000.0,
        "tax_amount": 0.0,
        "cart_discount_percent": 40.0,
        "items": [{"category": "FRAME", "item_total": 10000}],
    }
    out = regate_earn_after_edit(edited, user_id="sa-1")
    assert out["ok"] and out["clawed"] == 100
    acct = patched_loyalty["accounts"].find_by_id("cust-rg1")
    assert acct["balance_points"] == 0
    assert acct["lifetime_earned"] == 0
    # Converges: a second identical call claws nothing more.
    again = regate_earn_after_edit(edited, user_id="sa-1")
    assert again["ok"] and again["clawed"] == 0


def test_regate_on_an_unreadable_account_is_owed_never_points_spent(patched_loyalty, monkeypatch):
    """#1393 merge of #1397: a failed account read is UNKNOWN, never the empty
    seed find_or_create answers with (balance 0). Read as 0, the edit's claw
    looked like points already spent: balance_underflow, a false head-office
    task, and the claw never taken. It must stay owed (not ok, not underflow)
    and claw once the account reads again."""
    from api.routers.loyalty import regate_earn_after_edit

    _seed_earned_order(patched_loyalty, "cust-rgx", "ORD-RGX", 100)
    edited = {
        "order_id": "ORD-RGX",
        "customer_id": "cust-rgx",
        "grand_total": 10000.0,
        "tax_amount": 0.0,
        "cart_discount_percent": 40.0,
        "items": [{"category": "FRAME", "item_total": 10000}],
    }
    accounts = patched_loyalty["accounts"]
    coll = accounts.collection
    real_find_one = coll.find_one

    def blip(*a, **k):
        raise TimeoutError("loyalty_accounts read timed out")

    monkeypatch.setattr(coll, "find_one", blip)
    out = regate_earn_after_edit(edited, user_id="sa-1")
    monkeypatch.setattr(coll, "find_one", real_find_one)
    assert not out["ok"] and out["reason"] != "balance_underflow", out
    acct = accounts.find_by_id("cust-rgx")
    assert acct["balance_points"] == 100, "nothing moved on an unreadable account"
    again = regate_earn_after_edit(edited, user_id="sa-1")
    assert again["ok"] and again["clawed"] == 100, again
    assert accounts.find_by_id("cust-rgx")["balance_points"] == 0


def test_regate_never_credits(patched_loyalty):
    """An edit that makes the order MORE eligible does not mint points."""
    from api.routers.loyalty import regate_earn_after_edit

    _seed_earned_order(patched_loyalty, "cust-rg2", "ORD-RG2", 50)
    edited = {
        "order_id": "ORD-RG2",
        "customer_id": "cust-rg2",
        "grand_total": 100000.0,  # would earn 1000 if recredited
        "tax_amount": 0.0,
        "cart_discount_percent": 0.0,
        "items": [{"category": "FRAME", "item_total": 100000}],
    }
    out = regate_earn_after_edit(edited, user_id="sa-1")
    assert out["ok"] and out["clawed"] == 0
    acct = patched_loyalty["accounts"].find_by_id("cust-rg2")
    assert acct["balance_points"] == 50


def test_regate_partial_claw_on_line_mix(patched_loyalty):
    """Edit makes ONE of two lines ineligible -> claw only the difference."""
    from api.routers.loyalty import regate_earn_after_edit

    _seed_earned_order(patched_loyalty, "cust-rg3", "ORD-RG3", 100)
    edited = {
        "order_id": "ORD-RG3",
        "customer_id": "cust-rg3",
        "grand_total": 10000.0,
        "tax_amount": 0.0,
        "cart_discount_percent": 0.0,
        "items": [
            {"category": "FRAME", "item_total": 5000, "discount_percent": 40},
            {"category": "FRAME", "item_total": 5000},
        ],
    }
    out = regate_earn_after_edit(edited, user_id="sa-1")
    # target = 50 (clean line only) -> claw 100-50
    assert out["ok"] and out["clawed"] == 50
    acct = patched_loyalty["accounts"].find_by_id("cust-rg3")
    assert acct["balance_points"] == 50


def test_phantom_analytics_earn_doors_are_gone(client, auth_headers):
    """The ungated analytics-v2 earn/redeem endpoints are deleted (405/404)."""
    r1 = client.post(
        "/api/v1/analytics-v2/loyalty/earn",
        json={"customer_id": "c", "order_id": "o", "amount": 99999},
        headers=auth_headers,
    )
    r2 = client.post(
        "/api/v1/analytics-v2/loyalty/redeem",
        json={"customer_id": "c", "points": 10, "redemption_type": "discount"},
        headers=auth_headers,
    )
    assert r1.status_code in (404, 405)
    assert r2.status_code in (404, 405)


# ============================================================================
# Round-4 (panel probes turned regression tests): reversal-after-regate must
# not over-claw; stamp-stripped edited lines must not under-claw or over-earn.
# ============================================================================


class _FakeProductRepo:
    """mrp/offer lookups for the effective-discount re-derivation."""

    def __init__(self, products):
        self._p = products

    def find_by_id(self, pid):
        return self._p.get(pid)


def test_cancel_after_regate_claws_only_the_remainder(patched_loyalty):
    """Panel probe: earn 100 on A + 50 on B; edit-regate claws 40 on A; a
    later cancel of A must claw only the remaining 60 — final balance 50,
    not 10 (the pre-fix reversal ignored regate rows and double-clawed)."""
    from api.routers.loyalty import regate_earn_after_edit, reverse_for_cancel

    _seed_earned_order(patched_loyalty, "cust-rv1", "ORD-A", 100)
    _seed_earned_order(patched_loyalty, "cust-rv1", "ORD-B", 50)

    # Edit makes 40% of A's earn ineligible: one 4000 line at 40% discount,
    # one 6000 clean line -> target 60, claw 40.
    edited = {
        "order_id": "ORD-A",
        "customer_id": "cust-rv1",
        "grand_total": 10000.0,
        "tax_amount": 0.0,
        "cart_discount_percent": 0.0,
        "items": [
            {
                "category": "FRAME",
                "item_total": 4000,
                "discount_percent": 40,
                "effective_discount_percent": 40,
            },
            {
                "category": "FRAME",
                "item_total": 6000,
                "effective_discount_percent": 0,
            },
        ],
    }
    out = regate_earn_after_edit(edited, user_id="sa-1")
    assert out["ok"] and out["clawed"] == 40
    acct = patched_loyalty["accounts"].find_by_id("cust-rv1")
    assert acct["balance_points"] == 110  # 150 - 40

    rev = reverse_for_cancel("ORD-A", "cust-rv1")
    assert rev.get("ok"), rev
    acct = patched_loyalty["accounts"].find_by_id("cust-rv1")
    # Only the remaining 60 of A's earn is clawed; B's 50 stands.
    assert acct["balance_points"] == 50
    assert acct["lifetime_earned"] == 50  # 150 - 40 (regate) - 60 (cancel)


def test_regate_rederives_implied_discount_when_stamp_stripped(
    patched_loyalty, monkeypatch
):
    """Panel probe: a superadmin edit rebuilds lines WITHOUT the
    effective_discount_percent stamp. A typed-below-shelf price (10% under
    MRP, explicit 0%) must still zero that line's earn via the catalog
    re-derivation — pre-fix the regate clawed 10 instead of 100."""
    from api.routers import loyalty as loyalty_module
    from api.routers.loyalty import regate_earn_after_edit

    monkeypatch.setattr(
        loyalty_module,
        "get_product_repository",
        lambda: _FakeProductRepo({"p-shelf": {"mrp": 10000.0, "offer_price": None}}),
    )
    _seed_earned_order(patched_loyalty, "cust-rv2", "ORD-C", 100)
    edited = {
        "order_id": "ORD-C",
        "customer_id": "cust-rv2",
        "grand_total": 9000.0,
        "tax_amount": 0.0,
        "cart_discount_percent": 0.0,
        # Rebuilt line: no effective stamp, explicit 0%, unit_price 10% under
        # the catalog MRP -> ineligible (>=5%).
        "items": [
            {
                "category": "FRAME",
                "product_id": "p-shelf",
                "quantity": 1,
                "unit_price": 9000.0,
                "discount_percent": 0,
                "item_total": 9000.0,
            }
        ],
    }
    out = regate_earn_after_edit(edited, user_id="sa-1")
    assert out["ok"] and out["clawed"] == 100, out
    acct = patched_loyalty["accounts"].find_by_id("cust-rv2")
    assert acct["balance_points"] == 0


def test_manual_earn_rederives_implied_discount(
    client, auth_headers, patched_loyalty, monkeypatch
):
    """POST /earn on a stamp-stripped order (post-edit) must not mint points
    for a typed-below-shelf line."""
    from api.routers import loyalty as loyalty_module

    monkeypatch.setattr(
        loyalty_module,
        "get_product_repository",
        lambda: _FakeProductRepo({"p-shelf2": {"mrp": 10000.0, "offer_price": None}}),
    )
    patched_loyalty["orders"].seed(
        "ORD-D",
        "cust-rv3",
        9000.0,
        items=[
            {
                "category": "FRAME",
                "product_id": "p-shelf2",
                "quantity": 1,
                "unit_price": 9000.0,
                "discount_percent": 0,
                "item_total": 9000.0,
            }
        ],
    )
    r = client.post(
        "/api/v1/loyalty/earn",
        json={"customer_id": "cust-rv3", "order_id": "ORD-D"},
        headers=auth_headers,
    )
    assert r.status_code == 200, r.text
    assert r.json()["awarded"] == 0


def test_implied_ceiling_discount_table():
    """The single shared formula: at-ceiling 0; below-MRP implied; HQ item
    measured against OFFER (at-offer 0, below-offer positive); garbage 0."""
    from api.services.loyalty_engine import implied_ceiling_discount

    assert implied_ceiling_discount(200.0, 200.0, None) == 0.0
    assert abs(implied_ceiling_discount(180.0, 200.0, None) - 10.0) < 1e-9
    assert implied_ceiling_discount(150.0, 200.0, 150.0) == 0.0  # HQ at offer
    assert implied_ceiling_discount(120.0, 200.0, 150.0) > 0.0  # HQ below offer
    assert implied_ceiling_discount("??", 200.0, None) == 0.0
    assert implied_ceiling_discount(100.0, None, None) == 0.0
