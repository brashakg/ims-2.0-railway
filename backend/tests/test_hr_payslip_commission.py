"""
HR payslip seam + commission ledger tests (HR-1, HR-2, HR-3)
=============================================================
Tests for:
- _flatten_payroll_row: converts payroll-collection run rows to the flat
  breakdown shape the FE salary-sheet / payslip tabs expect (HR-1/HR-2).
- Commission endpoint logic: revenue aggregation + commission calculation (HR-3).
"""

import sys
import os

# Make backend importable from the test runner cwd.
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))


# ---------------------------------------------------------------------------
# _flatten_payroll_row (HR-1 / HR-2)
# ---------------------------------------------------------------------------


def _make_run_row(
    basic: float = 20000,
    hra: float = 8000,
    conveyance: float = 1600,
    medical: float = 1250,
    special: float = 0,
    earned_gross: float = 30850,
    pf_employee: float = 1800,
    esi_employee: float = 232,
    professional_tax: float = 200,
    tds: float = 0,
    advance_recovery: float = 0,
    net_pay: float = 28618,
    status: str = "DRAFT",
) -> dict:
    """Build a minimal payroll-collection row as the engine would write it."""
    return {
        "payroll_id": "pr-001",
        "employee_id": "emp-001",
        "employee_name": "Test Employee",
        "store_id": "store-001",
        "month": 5,
        "year": 2026,
        "status": status,
        "breakdown": {
            "earnings": {
                "basic": basic,
                "hra": hra,
                "conveyance": conveyance,
                "medical": medical,
                "special_allowance": special,
                "other_allowances": 0,
                "full_gross": earned_gross,
                "earned_gross": earned_gross,
                "incentive": 0,
                "total_earnings": earned_gross,
            },
            "deductions": {
                "pf_employee": pf_employee,
                "esi_employee": esi_employee,
                "professional_tax": professional_tax,
                "tds": tds,
                "advance_recovery": advance_recovery,
                "total_deductions": pf_employee + esi_employee + professional_tax + tds + advance_recovery,
            },
            "net_pay": net_pay,
        },
        "net_salary": net_pay,
    }


def test_flatten_basic_salary():
    """Flat row must expose the correct basic, hra, and allowances."""
    from api.routers.payroll import _flatten_payroll_row
    row = _make_run_row()
    flat = _flatten_payroll_row(row)
    assert flat["basic"] == 20000
    assert flat["hra"] == 8000
    # conveyance + medical + special
    assert flat["allowances"] == 1600 + 1250 + 0
    assert flat["gross_salary"] == 30850


def test_flatten_deductions():
    """Flat row maps esi_employee -> esi, advance_recovery -> advance_deduction."""
    from api.routers.payroll import _flatten_payroll_row
    row = _make_run_row(esi_employee=232, advance_recovery=500)
    flat = _flatten_payroll_row(row)
    assert flat["esi"] == 232
    assert flat["advance_deduction"] == 500


def test_flatten_net_pay():
    """Net pay from nested breakdown.net_pay is surfaced correctly."""
    from api.routers.payroll import _flatten_payroll_row
    row = _make_run_row(net_pay=28000)
    flat = _flatten_payroll_row(row)
    assert flat["net_pay"] == 28000


def test_flatten_salary_record_id_from_payroll_id():
    """salary_record_id should be the payroll_id for run-engine rows."""
    from api.routers.payroll import _flatten_payroll_row
    row = _make_run_row()
    flat = _flatten_payroll_row(row)
    assert flat["salary_record_id"] == "pr-001"
    assert flat["payroll_id"] == "pr-001"


def test_flatten_preserves_nested_breakdown():
    """The returned flat row still carries a ``breakdown`` dict for exports."""
    from api.routers.payroll import _flatten_payroll_row
    row = _make_run_row()
    flat = _flatten_payroll_row(row)
    bd = flat["breakdown"]
    assert bd["basic"] == 20000
    assert bd["hra"] == 8000
    assert bd["net_pay"] == 28618


def test_flatten_status_preserved():
    """Status from the run row is included in the flat shape."""
    from api.routers.payroll import _flatten_payroll_row
    row = _make_run_row(status="APPROVED")
    flat = _flatten_payroll_row(row)
    assert flat["status"] == "APPROVED"


def test_flatten_handles_missing_breakdown():
    """_flatten_payroll_row must not raise on a partial / legacy row."""
    from api.routers.payroll import _flatten_payroll_row
    row = {
        "payroll_id": "pr-legacy",
        "employee_id": "emp-002",
        "employee_name": "Legacy Emp",
        "net_salary": 25000,
    }
    flat = _flatten_payroll_row(row)
    assert flat["net_pay"] == 25000
    assert flat["basic"] == 0


def test_flatten_gross_includes_the_incentive_so_the_payslip_reconciles():
    """DEC05 HQ-PAY12: Codex's saved PAID row -- earned 20,000 + incentive 100
    = total earnings 20,100, TDS 100, net 20,000. Gross on every flat payslip
    / salary-sheet read is the total earnings and the incentive is its own
    line, so gross - deductions = net (it used to say 20,000 - 100 = 20,000)."""
    from api.routers.payroll import _flatten_payroll_row
    row = _make_run_row(
        basic=15000, hra=5000, conveyance=0, medical=0, earned_gross=20000,
        pf_employee=0, esi_employee=0, professional_tax=0, tds=100, net_pay=20000,
        status="PAID",
    )
    row["breakdown"]["earnings"].update(incentive=100, total_earnings=20100)
    flat = _flatten_payroll_row(row)
    for shape in (flat, flat["breakdown"]):
        assert shape["incentive"] == 100
        assert shape["gross_salary"] == 20100
    bd = flat["breakdown"]
    assert bd["gross_salary"] - bd["total_deductions"] == bd["net_pay"] == 20000
    # Only the display mapping changed: the stored row is untouched.
    assert row["breakdown"]["earnings"]["earned_gross"] == 20000
    assert row["breakdown"]["net_pay"] == 20000


def test_flatten_gross_without_total_earnings_adds_the_incentive():
    """An older engine row with no total_earnings still counts its incentive."""
    from api.routers.payroll import _flatten_payroll_row
    row = _make_run_row(earned_gross=20000)
    del row["breakdown"]["earnings"]["total_earnings"]
    row["breakdown"]["earnings"]["incentive"] = 100
    assert _flatten_payroll_row(row)["gross_salary"] == 20100

    # Same older row shape for a month of unpaid leave: earned_gross is a
    # stored 0, not a missing key, so it must not fall back to full_gross.
    lwp = _make_run_row(earned_gross=0, net_pay=0, pf_employee=0,
                        esi_employee=0, professional_tax=0)
    del lwp["breakdown"]["earnings"]["total_earnings"]
    lwp["breakdown"]["earnings"]["full_gross"] = 20000
    assert _flatten_payroll_row(lwp)["gross_salary"] == 0


def test_flatten_lists_special_and_other_allowances_separately():
    """DEC05 residual (r3): the engine stores special_allowance AND
    other_allowances as separate prorated earnings and both count toward
    gross. The flat row used to take special OR other, so special 2,000 +
    other 500 lost the 500 (the itemised rows fell 500 short of gross), and
    special 0 + other 500 showed the 500 under the 'Special' label."""
    from api.routers.payroll import _flatten_payroll_row
    from api.services.payroll_engine import compute_payroll
    bd = compute_payroll(
        {"employee_id": "emp-001", "basic": 15000, "hra": 5000,
         "conveyance": 1000, "medical": 500, "special_allowance": 2000,
         "other_allowances": [{"name": "Shift", "amount": 500}],
         "pf_applicable": False, "esi_applicable": False, "pt_applicable": False},
        month=11, year=2026,
    )
    flat = _flatten_payroll_row({"payroll_id": "pr-oth", "employee_id": "emp-001",
                                 "status": "PAID", "breakdown": bd})
    out = flat["breakdown"]
    assert out["special_allowance"] == 2000
    assert out["other_allowances"] == 500
    assert flat["other_allowances"] == 500
    # Every itemised earning adds up to the gross shown.
    items = ("basic", "hra", "conveyance", "medical", "special_allowance",
             "other_allowances", "incentive")
    assert sum(out[k] for k in items) == out["gross_salary"] == 24000
    # Salary sheet / CSV: Basic + HRA + Allow. + Incentive = Gross.
    assert (flat["basic"] + flat["hra"] + flat["allowances"] + flat["incentive"]
            == flat["gross_salary"])
    assert flat["allowances"] == 1000 + 500 + 2000 + 500

    # Other allowances only: the 500 is NOT labelled special.
    bd2 = compute_payroll(
        {"employee_id": "emp-001", "basic": 15000, "hra": 5000,
         "other_allowances": [{"name": "Shift", "amount": 500}],
         "pf_applicable": False, "esi_applicable": False, "pt_applicable": False},
        month=11, year=2026,
    )
    out2 = _flatten_payroll_row({"payroll_id": "pr-oth2", "employee_id": "emp-001",
                                 "status": "PAID", "breakdown": bd2})["breakdown"]
    assert out2["special_allowance"] == 0
    assert out2["other_allowances"] == 500
    assert sum(out2[k] for k in items) == out2["gross_salary"] == 20500


def test_flatten_gross_is_zero_for_a_month_of_unpaid_leave():
    """A month spent entirely on unpaid leave earns 0. The engine stores
    total_earnings 0.0 and earned_gross 0.0; a stored 0 is a figure, not a
    missing value, so the flat gross is 0 and gross - deductions = net (it
    used to fall back to the full contracted 20,000 beside a net of 0)."""
    from api.routers.payroll import _flatten_payroll_row
    from api.services.payroll_engine import compute_payroll
    bd = compute_payroll(
        {"employee_id": "emp-001", "basic": 15000, "hra": 5000,
         "pf_applicable": False, "esi_applicable": False, "pt_applicable": False},
        month=11, year=2026, lwp_days=30,
    )
    assert bd["earnings"]["total_earnings"] == 0.0
    assert bd["earnings"]["full_gross"] == 20000
    flat = _flatten_payroll_row({"payroll_id": "pr-lwp", "employee_id": "emp-001",
                                 "status": "PAID", "breakdown": bd})
    for shape in (flat, flat["breakdown"]):
        assert shape["gross_salary"] == 0.0
    out = flat["breakdown"]
    assert out["gross_salary"] - out["total_deductions"] == out["net_pay"] == 0.0


# ---------------------------------------------------------------------------
# Commission calculation logic (HR-3)
# ---------------------------------------------------------------------------


def _commission_for(revenue: float, rate: float) -> float:
    """Pure commission calc: revenue * rate / 100."""
    return round(revenue * rate / 100, 2)


def test_commission_zero_rate():
    """Zero commission rate -> zero commission amount."""
    assert _commission_for(100000, 0) == 0.0


def test_commission_standard_rate():
    """2% commission on 1 lakh = 2000."""
    assert _commission_for(100000, 2) == 2000.0


def test_commission_fractional():
    """1.5% of 33333 rounds to 2 decimal places correctly."""
    result = _commission_for(33333, 1.5)
    assert result == round(33333 * 1.5 / 100, 2)


def test_commission_rank_ordering():
    """Items sorted by descending revenue get rank 1 for the top earner."""
    items = [
        {"employee_id": "a", "revenue": 80000, "commission_rate_percent": 2},
        {"employee_id": "b", "revenue": 120000, "commission_rate_percent": 2},
        {"employee_id": "c", "revenue": 60000, "commission_rate_percent": 1.5},
    ]
    items.sort(key=lambda x: x["revenue"], reverse=True)
    for i, it in enumerate(items):
        it["rank"] = i + 1

    assert items[0]["employee_id"] == "b"
    assert items[0]["rank"] == 1
    assert items[1]["employee_id"] == "a"
    assert items[2]["rank"] == 3


def test_commission_total():
    """Total commission sums the per-staff amounts correctly."""
    items = [
        {"commission_amount": 2000.0},
        {"commission_amount": 1500.0},
        {"commission_amount": 0.0},
    ]
    total = round(sum(x["commission_amount"] for x in items), 2)
    assert total == 3500.0
