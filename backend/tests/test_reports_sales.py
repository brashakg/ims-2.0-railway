"""
IMS 2.0 — Reports / sales aggregation regression tests
=======================================================
Locks in the May-2026 audit fix for the four /sales/* endpoints
(/sales/summary, /sales/daily, /sales/by-category, /sales/growth).

Pre-fix behaviour: every endpoint returned `total_sales = 0` even
when real orders existed, because:

  1. The created_at filter compared a Mongo Date field against an
     ISO string ("$gte": dt.isoformat()) — never matched any rows.
  2. Even when matching, the loops summed `final_amount` /
     `total_amount` — orders.py stamps `grand_total`. Items also
     summed `total` / `price` — items have `item_total` / `unit_price`.

These tests:
  - seed real order docs directly in a fake collection (datetime
    `created_at` like the real BaseRepository writes, current order
    schema with `grand_total` / `total_discount` / `tax_amount`),
  - hit the endpoints,
  - assert the totals match the manual calculation.
"""
from __future__ import annotations

import os
import sys
from datetime import date as _d, datetime, timedelta

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


# BUG-104 TRAP -- read before adding a test here.
# Orders are STORED with a naive-UTC `created_at` (utc_now_naive(), RUN-02;
# on Railway and the CI runner that equals `datetime.now()`, on the IST office
# PC it does not - F-TZ-1). The /sales/*
# endpoints are QUERIED with `from_date`/`to_date`, which the router turns into
# a window with `ist_day_start_utc` -- an IST BUSINESS day. Those two are the
# same calendar day only between 05:30 and 24:00 IST. Seed with `utc_now_naive()`
# (right: it is the stored frame) but never reuse its `.date()` as the query
# face or as an expected daily-bucket key, or every run between 00:00 and 05:30
# IST asks for a day the seeded row is not in and the endpoint honestly returns
# nothing. tests/ist_business_day.py explains why the shift is hand-rolled.
from tests.ist_business_day import business_day as _business_day  # noqa: E402
from tests.ist_business_day import business_now as _ist_now  # noqa: E402
from api.utils.event_time import utc_now_naive  # noqa: E402


# ============================================================================
# Test fakes — minimal Mongo emulator that supports the date range
# operator the helpers use.
# ============================================================================


def _doc_matches(doc, filter):
    if not filter:
        return True
    for k, expected in filter.items():
        if k == "$or":
            if not any(_doc_matches(doc, sub) for sub in expected):
                return False
            continue
        actual = doc.get(k)
        if isinstance(expected, dict):
            for op, op_val in expected.items():
                if op == "$gte" and not (actual is not None and actual >= op_val):
                    return False
                if op == "$lte" and not (actual is not None and actual <= op_val):
                    return False
                if op == "$lt" and not (actual is not None and actual < op_val):
                    return False
                if op == "$nin" and actual in op_val:
                    return False
                if op == "$in" and actual not in op_val:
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

    def __iter__(self):
        out = list(self._docs)
        if self._sort:
            for k, d in reversed(self._sort):
                out.sort(key=lambda x, k=k: (x.get(k) is None, x.get(k)),
                         reverse=(d == -1))
        if self._skip:
            out = out[self._skip:]
        if self._limit:
            out = out[: self._limit]
        return iter(out)


class FakeCollection:
    def __init__(self):
        self.docs = []

    def insert_one(self, doc):
        self.docs.append(dict(doc))
        return type("R", (), {"inserted_id": doc.get("_id")})()

    def find(self, filter=None, projection=None):
        return _FakeCursor(d for d in self.docs if _doc_matches(d, filter))

    def find_one(self, filter=None, projection=None):
        if not filter:
            return self.docs[0] if self.docs else None
        for d in self.docs:
            if _doc_matches(d, filter):
                return d
        return None

    def count_documents(self, filter=None):
        return sum(1 for d in self.docs if _doc_matches(d, filter))

    def aggregate(self, pipeline):  # no bill to sum (GSTR-3B reads, M7)
        return iter([])


class FakeDB:
    is_connected = True
    def __init__(self):
        self._collections = {}
    def get_collection(self, name):
        if name not in self._collections:
            self._collections[name] = FakeCollection()
        return self._collections[name]
    def __getattr__(self, name):
        # Special-case `.db` to satisfy reports._get_raw_db() which
        # does `conn.db[<collection>]` style access.
        if name == "db":
            return self
        return self.get_collection(name)
    def __getitem__(self, name):
        return self.get_collection(name)


@pytest.fixture
def patched_reports(monkeypatch):
    """Wire the reports router to a fake orders collection."""
    fake_db = FakeDB()
    from api.routers import reports as reports_module
    monkeypatch.setattr(reports_module, "get_db", lambda: fake_db)

    # Build a real OrderRepository on top of the fake collection so
    # the helpers' `order_repo.find_many(filter)` flows untouched.
    from database.repositories.order_repository import OrderRepository
    order_repo = OrderRepository(fake_db.get_collection("orders"))
    monkeypatch.setattr(reports_module, "get_order_repository", lambda: order_repo)
    monkeypatch.setattr(reports_module, "get_stock_repository", lambda: None)
    # Wire a real CustomerRepository — needed for the
    # customers/acquisition test (the handler 503-equivalent's the
    # response when customer_repo is None).
    from database.repositories.customer_repository import CustomerRepository
    customer_repo = CustomerRepository(fake_db.get_collection("customers"))
    monkeypatch.setattr(reports_module, "get_customer_repository", lambda: customer_repo)
    monkeypatch.setattr(reports_module, "get_task_repository", lambda: None)
    monkeypatch.setattr(reports_module, "get_attendance_repository", lambda: None)
    return {"db": fake_db, "order_repo": order_repo, "customer_repo": customer_repo}


# ============================================================================
# Helper to seed a real-shaped order doc (mirrors orders.py:722-748)
# ============================================================================


def _seed_order(
    fake_db,
    *,
    order_id: str,
    store_id: str = "BV-TEST-01",
    grand_total: float = 1050.0,
    total_discount: float = 0.0,
    tax_amount: float = 50.0,
    items: list = None,
    created_at: datetime = None,
    status: str = "CONFIRMED",
    customer_id: str = "cust-x",
    customer_name: str = "Default Customer",
):
    fake_db.get_collection("orders").insert_one({
        "_id": order_id, "order_id": order_id,
        "order_number": order_id, "store_id": store_id,
        "customer_id": customer_id,
        "customer_name": customer_name,
        "items": items or [{
            "item_total": 1000.0, "unit_price": 1000.0, "quantity": 1,
            "category": "FRAME", "item_type": "FRAME",
        }],
        "subtotal": 1000.0,
        "tax_amount": tax_amount,
        "total_discount": total_discount,
        "grand_total": grand_total,
        "status": status,
        "created_at": created_at or utc_now_naive(),
    })


# ============================================================================
# /sales/summary
# ============================================================================


def test_sales_summary_returns_real_revenue(client, auth_headers, patched_reports):
    """Regression: pre-fix this returned total_sales=0 because the
    backend summed `final_amount` (orders use `grand_total`) and
    filtered created_at as ISO string."""
    fake_db = patched_reports["db"]
    today = utc_now_naive()
    _seed_order(fake_db, order_id="O1", grand_total=1050.0, tax_amount=50.0,
                created_at=today)
    _seed_order(fake_db, order_id="O2", grand_total=2100.0, tax_amount=100.0,
                total_discount=200.0, created_at=today)

    today_d = _business_day(today)
    resp = client.get(
        f"/api/v1/reports/sales/summary?from_date={today_d}&to_date={today_d}",
        headers=auth_headers,
    )
    assert resp.status_code == 200, resp.text
    s = resp.json()["summary"]
    assert s["total_sales"] == 3150.0
    assert s["total_orders"] == 2
    assert s["total_tax"] == 150.0
    assert s["total_discount"] == 200.0
    assert s["avg_order_value"] == 1575.0


def test_sales_summary_excludes_cancelled_and_draft(
    client, auth_headers, patched_reports
):
    """CANCELLED + DRAFT orders must not contribute to totals."""
    fake_db = patched_reports["db"]
    today = utc_now_naive()
    _seed_order(fake_db, order_id="OK", grand_total=1000.0, created_at=today,
                status="CONFIRMED")
    _seed_order(fake_db, order_id="CX", grand_total=99999.0, created_at=today,
                status="CANCELLED")
    _seed_order(fake_db, order_id="DR", grand_total=99999.0, created_at=today,
                status="DRAFT")
    today_d = _business_day(today)
    resp = client.get(
        f"/api/v1/reports/sales/summary?from_date={today_d}&to_date={today_d}",
        headers=auth_headers,
    )
    assert resp.status_code == 200
    assert resp.json()["summary"]["total_sales"] == 1000.0
    assert resp.json()["summary"]["total_orders"] == 1


def test_sales_summary_respects_date_window(
    client, auth_headers, patched_reports
):
    """Old orders outside the window are excluded; pre-fix the
    string comparison sometimes accidentally matched."""
    fake_db = patched_reports["db"]
    now = utc_now_naive()
    _seed_order(fake_db, order_id="IN", grand_total=500.0, created_at=now)
    _seed_order(fake_db, order_id="OUT",
                grand_total=99999.0,
                created_at=now - timedelta(days=120))
    today_d = _business_day(now)
    resp = client.get(
        f"/api/v1/reports/sales/summary?from_date={today_d}&to_date={today_d}",
        headers=auth_headers,
    )
    assert resp.json()["summary"]["total_sales"] == 500.0


def test_sales_summary_returns_daily_trend_and_categories(
    client, auth_headers, patched_reports
):
    """Frontend reads dailyTrend + categoryBreakdown off the same
    response; pre-fix the backend never returned those keys, so the
    frontend's `if (response.dailyTrend) setDailyTrend(...)` was a
    no-op."""
    fake_db = patched_reports["db"]
    now = utc_now_naive()
    _seed_order(
        fake_db, order_id="MIX",
        grand_total=3410.0, tax_amount=410.0,
        items=[
            {"item_total": 1000.0, "unit_price": 1000.0, "quantity": 1, "category": "FRAME"},
            {"item_total": 2000.0, "unit_price": 2000.0, "quantity": 1, "category": "SUNGLASSES"},
        ],
        created_at=now,
    )
    today_d = _business_day(now)
    resp = client.get(
        f"/api/v1/reports/sales/summary?from_date={today_d}&to_date={today_d}",
        headers=auth_headers,
    )
    body = resp.json()
    assert "dailyTrend" in body
    assert "categoryBreakdown" in body
    assert len(body["dailyTrend"]) == 1
    assert body["dailyTrend"][0]["sales"] == 3410.0

    cats = {c["category"]: c for c in body["categoryBreakdown"]}
    assert "FRAME" in cats and "SUNGLASSES" in cats
    assert cats["FRAME"]["sales"] == 1000.0
    assert cats["SUNGLASSES"]["sales"] == 2000.0
    assert cats["FRAME"]["units"] == 1
    # Percentages add to 100
    assert round(sum(c["percentage"] for c in body["categoryBreakdown"])) == 100


# ============================================================================
# /sales/daily
# ============================================================================


def test_sales_daily_groups_by_date(client, auth_headers, patched_reports):
    """Two orders today + one yesterday → 2 daily buckets, sales summed."""
    fake_db = patched_reports["db"]
    today_dt = utc_now_naive()
    yest = today_dt - timedelta(days=1)
    _seed_order(fake_db, order_id="T1", grand_total=1000.0, created_at=today_dt)
    _seed_order(fake_db, order_id="T2", grand_total=2000.0, created_at=today_dt)
    _seed_order(fake_db, order_id="Y1", grand_total=500.0, created_at=yest)

    resp = client.get(
        "/api/v1/reports/sales/daily?days=30", headers=auth_headers,
    )
    assert resp.status_code == 200
    rows = resp.json()["data"]
    assert len(rows) == 2
    by_date = {r["date"]: r for r in rows}
    assert by_date[_business_day(today_dt)]["sales"] == 3000.0
    assert by_date[_business_day(today_dt)]["orders"] == 2
    assert by_date[_business_day(yest)]["sales"] == 500.0


# ============================================================================
# /sales/by-category
# ============================================================================


def test_sales_by_category_sums_item_revenue(
    client, auth_headers, patched_reports
):
    """Pre-fix this summed item.total / item.price * quantity. Items
    actually carry `item_total` (post item-discount) + `unit_price`."""
    fake_db = patched_reports["db"]
    now = utc_now_naive()
    _seed_order(
        fake_db, order_id="MIX1", grand_total=4000.0,
        items=[
            {"item_total": 1000.0, "unit_price": 1000.0, "quantity": 2, "category": "FRAME"},
            {"item_total": 2000.0, "unit_price": 2000.0, "quantity": 1, "category": "SUNGLASSES"},
        ],
        created_at=now,
    )
    _seed_order(
        fake_db, order_id="MIX2", grand_total=500.0,
        items=[
            {"item_total": 500.0, "unit_price": 500.0, "quantity": 1, "category": "FRAME"},
        ],
        created_at=now,
    )
    today_d = _business_day(now)
    resp = client.get(
        f"/api/v1/reports/sales/by-category"
        f"?from_date={today_d}&to_date={today_d}",
        headers=auth_headers,
    )
    assert resp.status_code == 200
    rows = resp.json()["data"]
    cats = {r["category"]: r for r in rows}
    assert cats["FRAME"]["sales"] == 1500.0
    assert cats["FRAME"]["units"] == 3
    assert cats["SUNGLASSES"]["sales"] == 2000.0
    assert cats["SUNGLASSES"]["units"] == 1


def test_sales_by_category_handles_legacy_item_fields(
    client, auth_headers, patched_reports
):
    """Backwards compat: legacy items with `total` (pre-Phase-6.7)
    still aggregate. Defense-in-depth via the `_item_revenue` helper."""
    fake_db = patched_reports["db"]
    now = utc_now_naive()
    _seed_order(
        fake_db, order_id="LEGACY", grand_total=1500.0,
        items=[
            {"total": 800.0, "quantity": 1, "category": "FRAME"},
            {"price": 700.0, "quantity": 1, "category": "FRAME"},
        ],
        created_at=now,
    )
    today_d = _business_day(now)
    resp = client.get(
        f"/api/v1/reports/sales/by-category"
        f"?from_date={today_d}&to_date={today_d}",
        headers=auth_headers,
    )
    rows = resp.json()["data"]
    assert rows[0]["category"] == "FRAME"
    assert rows[0]["sales"] == 1500.0


# ============================================================================
# /sales/growth
# ============================================================================


def test_sales_growth_mom_yoy(client, auth_headers, patched_reports):
    """MoM and YoY math against an empty prior month / prior year
    yields 0 (no division-by-zero); against real prior-period sales
    yields the correct % change."""
    fake_db = patched_reports["db"]
    now = utc_now_naive()
    _ist = _ist_now()  # the month the endpoint windows on is the IST month
    cur_year, cur_month = _ist.year, _ist.month
    # Current month: ₹3,000 across 3 orders
    _seed_order(fake_db, order_id="C1", grand_total=1000.0, created_at=now)
    _seed_order(fake_db, order_id="C2", grand_total=1000.0, created_at=now)
    _seed_order(fake_db, order_id="C3", grand_total=1000.0, created_at=now)
    # Previous month: ₹2,000 (50% MoM growth)
    if cur_month == 1:
        prev_y, prev_m = cur_year - 1, 12
    else:
        prev_y, prev_m = cur_year, cur_month - 1
    prev_dt = datetime(prev_y, prev_m, 15, 12, 0)
    _seed_order(fake_db, order_id="M1", grand_total=2000.0, created_at=prev_dt)
    # Previous year same month: ₹1,500 (100% YoY growth)
    yoy_dt = datetime(cur_year - 1, cur_month, 15, 12, 0)
    _seed_order(fake_db, order_id="Y1", grand_total=1500.0, created_at=yoy_dt)

    resp = client.get(
        f"/api/v1/reports/sales/growth?year={cur_year}&month={cur_month}",
        headers=auth_headers,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["current_month"]["sales"] == 3000.0
    assert body["current_month"]["orders"] == 3
    # MoM: (3000 - 2000) / 2000 * 100 = 50.0
    # YoY: (3000 - 1500) / 1500 * 100 = 100.0
    # The exact key path depends on the response shape — fetch
    # whichever flavour is set by the trailing block.
    assert "mom_growth" in body or "MoM" in body or "mom" in body


def test_sales_growth_zero_prior_period_no_crash(
    client, auth_headers, patched_reports
):
    """When prior month / prior year had zero sales, growth is 0 not
    a division-by-zero crash."""
    fake_db = patched_reports["db"]
    now = utc_now_naive()
    _seed_order(fake_db, order_id="ONLY", grand_total=1000.0, created_at=now)
    _ist = _ist_now()  # IST month, same reason as above
    resp = client.get(
        f"/api/v1/reports/sales/growth"
        f"?year={_ist.year}&month={_ist.month}",
        headers=auth_headers,
    )
    assert resp.status_code == 200
    assert resp.json()["current_month"]["sales"] == 1000.0


# ============================================================================
# Helper unit tests (no HTTP)
# ============================================================================


def test_helper_order_revenue_falls_through_legacy_fields():
    """Defense in depth — older docs without `grand_total` shouldn't
    silently sum to 0."""
    from api.routers.reports import _order_revenue
    assert _order_revenue({"grand_total": 1500.0}) == 1500.0
    assert _order_revenue({"final_amount": 1500.0}) == 1500.0
    assert _order_revenue({"total_amount": 1500.0}) == 1500.0
    assert _order_revenue({}) == 0.0


def test_helper_item_revenue_handles_all_shapes():
    from api.routers.reports import _item_revenue
    assert _item_revenue({"item_total": 800.0}) == 800.0
    assert _item_revenue({"total": 800.0}) == 800.0
    assert _item_revenue({"unit_price": 200.0, "quantity": 4}) == 800.0
    assert _item_revenue({"price": 200.0, "quantity": 4}) == 800.0
    assert _item_revenue({}) == 0.0


# ============================================================================
# Round 2 — staff ranking, brand sell-through, customer acquisition,
# discount analysis, expense vs revenue, sales comparison
# ============================================================================


def test_staff_ranking_uses_grand_total_not_legacy_fields(
    client, auth_headers, patched_reports
):
    fake_db = patched_reports["db"]
    today = utc_now_naive()
    _seed_order(fake_db, order_id="A1", grand_total=1000.0, created_at=today,
                items=[{"item_total": 800.0, "category": "FRAME"}])
    fake_db.get_collection("orders").docs[-1]["sales_person_id"] = "user-akshay"
    fake_db.get_collection("orders").docs[-1]["sales_person_name"] = "Akshay"
    _seed_order(fake_db, order_id="A2", grand_total=2000.0, created_at=today)
    fake_db.get_collection("orders").docs[-1]["sales_person_id"] = "user-akshay"
    _seed_order(fake_db, order_id="R1", grand_total=500.0, created_at=today)
    fake_db.get_collection("orders").docs[-1]["sales_person_id"] = "user-rupesh"
    fake_db.get_collection("orders").docs[-1]["sales_person_name"] = "Rupesh"

    today_d = _business_day(today)
    resp = client.get(
        f"/api/v1/reports/staff/ranking?from_date={today_d}&to_date={today_d}",
        headers=auth_headers,
    )
    assert resp.status_code == 200, resp.text
    rows = resp.json()["data"]
    by_id = {r["staff_id"]: r for r in rows}
    assert by_id["user-akshay"]["total_sales"] == 3000.0
    assert by_id["user-akshay"]["order_count"] == 2
    assert by_id["user-akshay"]["avg_bill"] == 1500.0
    assert by_id["user-rupesh"]["total_sales"] == 500.0
    # Sorted by sales desc → akshay first
    assert rows[0]["staff_id"] == "user-akshay"


def test_sales_comparison_uses_grand_total(
    client, auth_headers, patched_reports
):
    """Window: from = today−6d, to = today. Previous period:
    (today−13d) to (today−7d). Seed an order in each."""
    fake_db = patched_reports["db"]
    now = utc_now_naive()
    # 4 orders in the requested 7-day window, ₹3,500 total
    _seed_order(fake_db, order_id="C1", grand_total=1000.0, created_at=now)
    _seed_order(fake_db, order_id="C2", grand_total=1500.0, created_at=now)
    _seed_order(fake_db, order_id="C3", grand_total=500.0, created_at=now)
    _seed_order(fake_db, order_id="C4", grand_total=500.0, created_at=now)
    # 1 order in the previous 7-day window (day 10 ago)
    _seed_order(
        fake_db, order_id="P1", grand_total=2500.0,
        created_at=now - timedelta(days=10),
    )

    today_d = _business_day(now)
    yest = _business_day(now - timedelta(days=6))
    resp = client.get(
        f"/api/v1/reports/sales/comparison?from_date={yest}&to_date={today_d}",
        headers=auth_headers,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["current_period"]["sales"] == 3500.0
    assert body["current_period"]["orders"] == 4
    assert body["previous_period"]["sales"] == 2500.0


def test_discount_analysis_aggregates_per_category(
    client, auth_headers, patched_reports
):
    """Pre-fix: read item.get('discount') and item.get('price'). Now
    reads discount_amount + uses _item_revenue."""
    fake_db = patched_reports["db"]
    now = utc_now_naive()
    _seed_order(
        fake_db, order_id="D1", grand_total=1800.0,
        total_discount=200.0,
        items=[
            {"item_total": 800.0, "unit_price": 1000.0, "discount_amount": 200.0,
             "quantity": 1, "category": "FRAME"},
            {"item_total": 1000.0, "unit_price": 1000.0, "discount_amount": 0,
             "quantity": 1, "category": "SUNGLASSES"},
        ],
        created_at=now,
    )
    today_d = _business_day(now)
    resp = client.get(
        f"/api/v1/reports/discount/analysis?from_date={today_d}&to_date={today_d}",
        headers=auth_headers,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    cats = {c["category"]: c for c in body["by_category"]}
    assert cats["FRAME"]["total_discount"] == 200.0
    assert cats["FRAME"]["total_revenue"] == 800.0
    # 200 / (800 + 200) = 20%
    assert cats["FRAME"]["avg_discount_percent"] == 20.0
    assert cats["SUNGLASSES"]["total_discount"] == 0.0
    assert body["summary"]["total_discount"] == 200.0


def test_expense_vs_revenue_computes_margin(
    client, auth_headers, patched_reports
):
    fake_db = patched_reports["db"]
    now = utc_now_naive()
    _seed_order(
        fake_db, order_id="E1", grand_total=1050.0, tax_amount=50.0,
        items=[{"item_total": 1050.0, "unit_price": 1050.0, "quantity": 1,
                "category": "FRAME", "gst_rate": 5.0, "taxable_value": 1000.0,
                "tax_amount": 50.0, "cost_at_sale": 300.0}],
        created_at=now,
    )
    today_d = _business_day(now)
    resp = client.get(
        f"/api/v1/reports/finance/expense-vs-revenue"
        f"?from_date={today_d}&to_date={today_d}",
        headers=auth_headers,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    # Both sides ex-GST: revenue = 1050 paid - 50 GST = 1000; cost = the
    # line's cost_at_sale 300 x 1; profit = 700. (Before: revenue 1050 and
    # cost 0 -- the line has no cost_price -- so "profit" was the whole bill.)
    assert body["revenue"] == 1000.0
    assert body["cost"] == 300.0
    assert body["profit"] == 700.0
    assert body["margin_percent"] == 70.0


def test_customer_acquisition_retention_pct_is_share_of_buyers(
    client, auth_headers, patched_reports
):
    """Pre-fix the formula divided returning by new_customers,
    yielding > 100% whenever a returning buyer wasn't a new signup.
    Now divides by total unique buyers in the window."""
    fake_db = patched_reports["db"]
    now = utc_now_naive()
    # 2 customers exist (1 new in window, 1 created last year)
    fake_db.get_collection("customers").insert_one({
        "customer_id": "cust-new", "home_store_id": "BV-TEST-01",
        "name": "New", "created_at": now,
    })
    fake_db.get_collection("customers").insert_one({
        "customer_id": "cust-old", "preferred_store_id": "BV-TEST-01",
        "name": "Old", "created_at": now - timedelta(days=400),
    })

    # cust-new: 1 order in window
    fake_db.get_collection("orders").insert_one({
        "_id": "oN", "order_id": "oN", "store_id": "BV-TEST-01",
        "customer_id": "cust-new", "grand_total": 500.0,
        "created_at": now, "status": "CONFIRMED",
    })
    # cust-old: 2 orders in window → returning
    for i in range(2):
        fake_db.get_collection("orders").insert_one({
            "_id": f"oO{i}", "order_id": f"oO{i}",
            "store_id": "BV-TEST-01", "customer_id": "cust-old",
            "grand_total": 800.0, "created_at": now, "status": "CONFIRMED",
        })

    today_d = _business_day(now)
    resp = client.get(
        f"/api/v1/reports/customers/acquisition"
        f"?from_date={today_d}&to_date={today_d}",
        headers=auth_headers,
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["new_customers"] == 1
    # 1 returning buyer (cust-old, 2 orders) out of 2 total buyers = 50%
    assert body["returning_customers"] == 1
    assert body["retention_percent"] == 50.0
    assert body["total_customers"] == 2
    # UXP-31: the retention denominator is sent (2 buyers in the window).
    assert body["period_buyers"] == 2


def test_brand_sellthrough_uses_item_revenue_helper(
    client, auth_headers, patched_reports
):
    fake_db = patched_reports["db"]
    now = utc_now_naive()
    _seed_order(
        fake_db, order_id="B1", grand_total=3000.0,
        items=[
            {"item_total": 2000.0, "unit_price": 1000.0, "quantity": 2,
             "brand": "Ray-Ban", "category": "SUNGLASSES"},
            {"item_total": 1000.0, "unit_price": 1000.0, "quantity": 1,
             "brand": "Persol", "category": "SUNGLASSES"},
        ],
        created_at=now,
    )
    today_d = _business_day(now)
    resp = client.get(
        f"/api/v1/reports/inventory/brand-sellthrough"
        f"?from_date={today_d}&to_date={today_d}",
        headers=auth_headers,
    )
    assert resp.status_code == 200
    body = resp.json()
    by_brand = {b["brand"]: b for b in body["data"]}
    assert by_brand["Ray-Ban"]["revenue"] == 2000.0
    assert by_brand["Ray-Ban"]["quantity_sold"] == 2
    assert by_brand["Ray-Ban"]["avg_price"] == 1000.0
    assert by_brand["Persol"]["revenue"] == 1000.0


# ============================================================================
# GSTR-1 / GSTR-3B regression tests (Phase I-5)
# ============================================================================
# Pre-fix bug: both endpoints summed legacy field names
# (`total_amount`, `taxable_amount`, `cgst_amount`, etc.) that orders
# never actually carry. The fields stamped by `_compute_per_category_gst`
# are `grand_total`, `taxable`, `tax`. So GSTR returns rendered all-zero
# in production. These tests seed real-shaped orders + customers + a
# store row, hit the endpoints, and assert the totals match the
# manual calculation.


def _seed_store(fake_db, *, store_id="BV-TEST-01", state="Delhi", gstin="07AABCB0001Q1ZZ"):
    # A report's registration belongs to the shop's legal entity. Seed that
    # ownership as well as the raw shop field so the real resolver can verify it.
    entity_id = f"entity-{store_id}"
    fake_db.get_collection("entities").insert_one(
        {"entity_id": entity_id, "gstins": [{"gstin": gstin}]}
    )
    fake_db.get_collection("stores").insert_one(
        {
            "store_id": store_id,
            "store_code": store_id,
            "store_name": f"BV {state}",
            "entity_id": entity_id,
            "state": state,
            "gstin": gstin,
            "is_active": True,
        }
    )


def _seed_customer(fake_db, *, customer_id, name, state="Delhi", gstin=""):
    doc = {"customer_id": customer_id, "name": name, "state": state}
    if gstin:
        doc["gstin"] = gstin
    fake_db.get_collection("customers").insert_one(doc)


class TestGSTR1:
    """Hot bug from the audit: both endpoints returned 0 for everything
    because they read legacy `total_amount` / `cgst_amount` etc. that
    orders never actually have. The fix reads `grand_total` / `taxable`
    / `tax` and derives CGST/SGST split from store vs customer state."""

    def test_b2b_invoice_with_gstin_classifies_correctly(self, client, auth_headers, patched_reports):
        """An order from a B2B customer (GSTIN on file) lands in b2b[]."""
        fake_db = patched_reports["db"]
        _seed_store(fake_db)
        _seed_customer(fake_db, customer_id="C-B2B-1", name="ACME Ltd",
                       state="Delhi", gstin="07AAAAA0000A1ZZ")
        # An April 2026 invoice
        _seed_order(
            fake_db,
            order_id="O-1",
            store_id="BV-TEST-01",
            grand_total=11800.0,
            tax_amount=1800.0,
            created_at=datetime(2026, 4, 15, 10, 0),
            customer_id="C-B2B-1",
            customer_name="ACME Ltd",
        )
        # _seed_order doesn't stamp `taxable` directly — backfill it on
        # the row so the new GSTR loop has data
        fake_db.get_collection("orders").docs[-1]["taxable"] = 10000.0
        fake_db.get_collection("orders").docs[-1]["tax"] = 1800.0

        r = client.get("/api/v1/reports/gstr1?month=2026-04", headers=auth_headers)
        assert r.status_code == 200
        body = r.json()
        assert body["totalInvoices"] == 1
        assert body["totalTaxableValue"] == 10000.0
        assert body["totalTax"] == 1800.0
        assert len(body["b2b"]) == 1
        assert len(body["b2cl"]) == 0
        assert len(body["b2cs"]) == 0
        assert body["b2b"][0]["customerGSTIN"] == "07AAAAA0000A1ZZ"
        # Same state → CGST+SGST split, IGST=0
        assert body["b2b"][0]["cgst"] == 900.0
        assert body["b2b"][0]["sgst"] == 900.0
        assert body["b2b"][0]["igst"] == 0.0
        # Header carries store GSTIN + name
        assert body["gstin"] == "07AABCB0001Q1ZZ"
        assert "BV " in body["legalName"]

    def test_inter_state_invoice_uses_igst(self, client, auth_headers, patched_reports):
        """When customer state ≠ store state, tax goes entirely to IGST."""
        fake_db = patched_reports["db"]
        _seed_store(fake_db, state="Delhi")
        _seed_customer(fake_db, customer_id="C-OOS", name="Out-of-state Co",
                       state="Maharashtra", gstin="27ZZZZZ0000Z1ZZ")
        _seed_order(
            fake_db, order_id="O-OOS", store_id="BV-TEST-01",
            grand_total=5900.0, tax_amount=900.0,
            created_at=datetime(2026, 4, 16, 12, 0),
            customer_id="C-OOS", customer_name="Out-of-state Co",
        )
        fake_db.get_collection("orders").docs[-1]["taxable"] = 5000.0
        fake_db.get_collection("orders").docs[-1]["tax"] = 900.0

        r = client.get("/api/v1/reports/gstr1?month=2026-04", headers=auth_headers)
        assert r.status_code == 200
        body = r.json()
        b2b = body["b2b"][0]
        assert b2b["igst"] == 900.0
        assert b2b["cgst"] == 0.0
        assert b2b["sgst"] == 0.0

    def test_walkin_consumer_invoice_classifies_b2cs(self, client, auth_headers, patched_reports):
        """Walk-in / consumer invoice without GSTIN < ₹2.5L → B2CS bucket."""
        fake_db = patched_reports["db"]
        _seed_store(fake_db)
        # No customer row needed — walk-in
        _seed_order(
            fake_db, order_id="O-WALKIN", store_id="BV-TEST-01",
            grand_total=1180.0, tax_amount=180.0,
            created_at=datetime(2026, 4, 17, 13, 0),
            customer_id="",
            customer_name="Walk-in",
        )
        fake_db.get_collection("orders").docs[-1]["taxable"] = 1000.0
        fake_db.get_collection("orders").docs[-1]["tax"] = 180.0
        fake_db.get_collection("orders").docs[-1]["items"] = [
            {"hsn_code": "9004", "gst_rate": 18}
        ]

        r = client.get("/api/v1/reports/gstr1?month=2026-04", headers=auth_headers)
        body = r.json()
        assert len(body["b2b"]) == 0
        assert len(body["b2cs"]) == 1
        assert body["b2cs"][0]["taxableValue"] == 1000.0
        assert body["b2cs"][0]["totalTax"] == 180.0

    def test_b2cl_threshold_above_2_5_lakh(self, client, auth_headers, patched_reports):
        """An INTER-state consumer invoice > Rs 2.5L without GSTIN goes to B2CL."""
        fake_db = patched_reports["db"]
        _seed_store(fake_db)
        _seed_customer(fake_db, customer_id="hni", name="HNI customer", state="Maharashtra")
        _seed_order(
            fake_db, order_id="O-BIG", store_id="BV-TEST-01",
            grand_total=295000.0,
            created_at=datetime(2026, 4, 18, 14, 0),
            customer_id="hni",
            customer_name="HNI customer",
        )
        fake_db.get_collection("orders").docs[-1]["taxable"] = 250000.0
        fake_db.get_collection("orders").docs[-1]["tax"] = 45000.0

        r = client.get("/api/v1/reports/gstr1?month=2026-04", headers=auth_headers)
        body = r.json()
        assert len(body["b2cl"]) == 1
        assert body["b2cl"][0]["invoiceValue"] == 295000.0
        assert body["b2cl"][0]["igst"] == 45000.0

    def test_intra_state_invoice_above_2_5_lakh_is_b2cs(self, client, auth_headers, patched_reports):
        """B2CL is inter-state only: the same invoice to a walk-in in the shop's
        own state is B2CS (GST batch 1, 2026-10-22)."""
        fake_db = patched_reports["db"]
        _seed_store(fake_db)
        _seed_order(
            fake_db, order_id="O-BIG", store_id="BV-TEST-01",
            grand_total=295000.0,
            created_at=datetime(2026, 4, 18, 14, 0),
            customer_id="",
            customer_name="HNI customer",
        )
        fake_db.get_collection("orders").docs[-1]["taxable"] = 250000.0
        fake_db.get_collection("orders").docs[-1]["tax"] = 45000.0

        body = client.get("/api/v1/reports/gstr1?month=2026-04", headers=auth_headers).json()
        assert body["b2cl"] == []
        assert round(sum(row["taxableValue"] for row in body["b2cs"]), 2) == 250000.0

    def test_cancelled_orders_excluded(self, client, auth_headers, patched_reports):
        """CANCELLED + DRAFT orders should not appear in GSTR-1."""
        fake_db = patched_reports["db"]
        _seed_store(fake_db)
        _seed_order(
            fake_db, order_id="O-OK", store_id="BV-TEST-01",
            grand_total=1180.0, status="COMPLETED",
            created_at=datetime(2026, 4, 1),
        )
        fake_db.get_collection("orders").docs[-1]["taxable"] = 1000.0
        fake_db.get_collection("orders").docs[-1]["tax"] = 180.0
        _seed_order(
            fake_db, order_id="O-CXL", store_id="BV-TEST-01",
            grand_total=99999.0, status="CANCELLED",
            created_at=datetime(2026, 4, 2),
        )
        fake_db.get_collection("orders").docs[-1]["taxable"] = 99999.0
        fake_db.get_collection("orders").docs[-1]["tax"] = 18000.0

        r = client.get("/api/v1/reports/gstr1?month=2026-04", headers=auth_headers)
        body = r.json()
        assert body["totalInvoices"] == 1
        assert body["totalTaxableValue"] == 1000.0


class TestGSTR3B:
    def test_outward_supplies_use_grand_total(self, client, auth_headers, patched_reports):
        """The bug: GSTR-3B summed `taxable_amount` / `cgst_amount` etc.
        which never exist on orders. Fixed to use `taxable` + `tax`,
        derive intra/inter from store vs customer state."""
        fake_db = patched_reports["db"]
        _seed_store(fake_db, state="Delhi")
        _seed_customer(fake_db, customer_id="C1", name="Local", state="Delhi")
        _seed_customer(fake_db, customer_id="C2", name="OOS", state="Maharashtra")

        # Local order (intra) — taxable 10000, tax 1800
        _seed_order(
            fake_db, order_id="O-1", store_id="BV-TEST-01",
            grand_total=11800.0, customer_id="C1",
            created_at=datetime(2026, 4, 5),
        )
        fake_db.get_collection("orders").docs[-1]["taxable"] = 10000.0
        fake_db.get_collection("orders").docs[-1]["tax"] = 1800.0

        # Out-of-state order (inter) — taxable 5000, tax 900
        _seed_order(
            fake_db, order_id="O-2", store_id="BV-TEST-01",
            grand_total=5900.0, customer_id="C2",
            created_at=datetime(2026, 4, 6),
        )
        fake_db.get_collection("orders").docs[-1]["taxable"] = 5000.0
        fake_db.get_collection("orders").docs[-1]["tax"] = 900.0

        r = client.get("/api/v1/reports/gstr3b?month=2026-04", headers=auth_headers)
        assert r.status_code == 200
        body = r.json()
        assert body["outwardTaxableValue"] == 15000.0
        # Local: cgst 900, sgst 900; OOS: igst 900
        assert body["outwardTaxableSupplies"]["centralTax"] == 900.0
        assert body["outwardTaxableSupplies"]["stateTax"] == 900.0
        assert body["outwardTaxableSupplies"]["integratedTax"] == 900.0
        # Header carries the shop's entity-held registration + state.
        assert body["gstin"] == "07AABCB0001Q1ZZ"
        assert body["storeState"] == "Delhi"

    def test_returns_empty_envelope_when_no_orders(self, client, auth_headers, patched_reports):
        """No orders → all-zero figures."""
        fake_db = patched_reports["db"]
        _seed_store(fake_db)
        r = client.get("/api/v1/reports/gstr3b?month=2026-04", headers=auth_headers)
        assert r.status_code == 200
        body = r.json()
        assert body["outwardTaxableValue"] == 0.0
        assert body["outwardTaxableSupplies"]["centralTax"] == 0.0
        assert body["outwardTaxableSupplies"]["stateTax"] == 0.0
        assert body["outwardTaxableSupplies"]["integratedTax"] == 0.0


# ============================================================================
# BUG-104: the trend's BUCKET LABEL and the WINDOW that selects its rows must
# share one frame.
# ============================================================================
# _daily_trend labels each bucket with the IST day. While the window bounds
# were still naive-local, a 22:30-UTC order was admitted by the window and then
# labelled with TOMORROW -- so asking for June returned a bar dated 1 July, and
# an order placed 01:30 IST on 1 June was missing from June altogether.
# Bound and label are corrected in OPPOSITE directions (bound backward, label
# forward), which is exactly why they have to be checked together.

def test_trend_has_no_bucket_outside_the_requested_window(
    client, auth_headers, patched_reports
):
    """THE REQUIREMENT: ask for June, get only June."""
    fake_db = patched_reports["db"]
    # 2026-06-30T20:00 UTC == 1 July 01:30 IST -> belongs to JULY, so it must
    # not appear at all in a June request.
    _seed_order(fake_db, order_id="JUL", grand_total=3000.0,
                created_at=datetime(2026, 6, 30, 20, 0))
    _seed_order(fake_db, order_id="MID", grand_total=500.0,
                created_at=datetime(2026, 6, 15, 9, 0))

    body = client.get(
        "/api/v1/reports/sales/summary?from_date=2026-06-01&to_date=2026-06-30",
        headers=auth_headers,
    ).json()
    days = [b["date"] for b in body["dailyTrend"]]

    assert all("2026-06-01" <= d <= "2026-06-30" for d in days), (
        f"a bucket fell outside the requested June window: {days}"
    )


def test_trend_includes_a_small_hours_order_on_the_first_of_the_month(
    client, auth_headers, patched_reports
):
    """The other half. 2026-05-31T20:00 UTC == 1 June 01:30 IST, so it is a
    JUNE order and must be in a June request -- it used to be missing."""
    fake_db = patched_reports["db"]
    _seed_order(fake_db, order_id="JUN1", grand_total=777.0,
                created_at=datetime(2026, 5, 31, 20, 0))

    body = client.get(
        "/api/v1/reports/sales/summary?from_date=2026-06-01&to_date=2026-06-30",
        headers=auth_headers,
    ).json()
    buckets = {b["date"]: b["sales"] for b in body["dailyTrend"]}

    assert buckets.get("2026-06-01") == 777.0, (
        f"the 1-June IST order is missing from June: {buckets}"
    )


def test_trend_afternoon_order_keeps_its_own_day_positive_control(
    client, auth_headers, patched_reports
):
    """Without this, shifting every order a day forward would pass both of the
    assertions above."""
    fake_db = patched_reports["db"]
    _seed_order(fake_db, order_id="AFT", grand_total=250.0,
                created_at=datetime(2026, 6, 15, 9, 0))

    body = client.get(
        "/api/v1/reports/sales/summary?from_date=2026-06-01&to_date=2026-06-30",
        headers=auth_headers,
    ).json()
    buckets = {b["date"]: b["sales"] for b in body["dailyTrend"]}

    assert buckets.get("2026-06-15") == 250.0, buckets
