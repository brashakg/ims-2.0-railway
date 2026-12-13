"""
IMS 2.0 - HR Employee Self-Service Router
=========================================
Own-data reads for ANY authenticated employee (floor staff included).

Why this is a SEPARATE router (not part of hr.py / payroll.py):
    The ``/api/v1/hr`` and ``/api/v1/payroll`` routers are mounted in main.py
    behind a router-level finance-role gate
    (``dependencies=[Depends(require_roles(*_FINANCE_ROLES))]`` where
    _FINANCE_ROLES = ADMIN/AREA_MANAGER/STORE_MANAGER/ACCOUNTANT). That gate
    means a Sales Staff / Cashier / Optometrist / Workshop role gets a 403 on
    EVERY route under those prefixes -- including the existing "self-read"
    payslip / commission endpoints. So floor staff had no way to see their own
    attendance, payslip, commission or leaves.

    This router is mounted at the SAME ``/api/v1/hr`` prefix but WITHOUT the
    finance gate (mirroring how ``roster_router`` is mounted separately in
    main.py). Every endpoint is pinned to the REQUESTING user (current_user) --
    there is NO ``employee_id`` parameter, so a staff member can only ever read
    their own data. No privilege-escalation surface.

No records => a valid empty-but-shaped payload. A missing database or a failed
read is a 503 (never zeros the screen would show as "nothing this month"); the
config-shaped reads (leave policy, payslip list) keep their own documented
fallbacks.
"""

from api.utils.event_time import utc_now_iso

from fastapi import APIRouter, Depends, HTTPException, Query
from typing import Optional
from datetime import datetime
from calendar import monthrange
import logging

from .auth import get_current_user
from ..dependencies import get_leave_repository
from ..utils.ist import ist_date_str, ist_month_window_utc, now_ist
from ..services.name_resolver import order_actor_id
from ..services.online_order_status import SALE_DONE_STATUSES

# The ONE leave-apply door lives in hr.py (validation, overlap 409, F26
# fast-path approval request, manager bell). It is self-pinned (employee taken
# from current_user, never the body) but unreachable by floor staff because
# hr_router is mounted behind the _FINANCE_ROLES gate. /me/leaves POST below
# DELEGATES to it -- no second implementation of the apply rule.
from .hr import LeaveCreate, apply_leave as _hr_apply_leave
from .hr import check_in as _hr_check_in, check_out as _hr_check_out
from .hr import legacy_day_range

logger = logging.getLogger(__name__)

router = APIRouter()

# R13: self check-in / check-out. The ONE implementation (geo-fence, late
# mark, idempotent day row) stays in hr.py; it is registered HERE, outside the
# finance-role gate, so floor staff can record their own attendance. Both are
# pinned to current_user (no employee_id), and the store goes through
# validate_store_access, so a caller can only clock themselves in at a store
# they belong to. Same paths as before -> no client change for managers.
router.add_api_route("/attendance/check-in", _hr_check_in, methods=["POST"])
router.add_api_route("/attendance/check-out", _hr_check_out, methods=["POST"])


def _applied_day(raw) -> str:
    """IST calendar day of a leave application's `applied_at`.

    BUG-104, VALUE rule via parse-then-shift: hr.py writes applied_at as
    datetime.now().isoformat() == a NAIVE-UTC ISO string (Railway runs UTC),
    so slicing [:10] showed an employee who applied 00:00-05:30 IST
    YESTERDAY's date. The frame is known from the writer, so parse to the
    instant first, then take the IST day. Junk falls back to the old
    first-10-chars behaviour; missing -> ''.
    """
    if not raw:
        return ""
    try:
        parsed = datetime.fromisoformat(str(raw)[:19])
    except (ValueError, TypeError):
        return str(raw)[:10]
    return ist_date_str(parsed)


def _get_db():
    """Shared DB-handle helper (CLAUDE.md convention). None => DB not connected."""
    try:
        from database.connection import get_db

        return get_db().db
    except Exception:
        return None


def _caller_id(current_user: dict) -> Optional[str]:
    return current_user.get("user_id") or current_user.get("id")


def _month_year(month: Optional[int], year: Optional[int]) -> tuple:
    """Resolve (month, year), defaulting to the current IST calendar month."""
    now = now_ist()
    m = month if (month and 1 <= month <= 12) else now.month
    y = year if (year and 2020 <= year <= 2100) else now.year
    return m, y


# ============================================================================
# OWN ATTENDANCE
# ============================================================================


_ATTENDANCE_READ_FAILED = "Your attendance could not be loaded just now. Please try again."
_LEAVES_READ_FAILED = "Your leaves could not be loaded just now. Please try again."
_COMMISSION_READ_FAILED = "Your commission could not be loaded just now. Please try again."


@router.get("/me/attendance")
async def my_attendance(
    month: Optional[int] = Query(None, ge=1, le=12),
    year: Optional[int] = Query(None, ge=2020, le=2100),
    current_user: dict = Depends(get_current_user),
):
    """The requesting employee's OWN attendance for one calendar month.

    Returns per-day status codes plus rolled-up counts (present / absent /
    half_day / leave / late). Reads the ``attendance`` collection filtered to
    the caller's employee_id -- never another employee's. A failed read is a
    503, never an empty month / "not checked in" (#1433). Legacy rows whose
    ``date`` is a BSON datetime are read like the string rows the writers use.
    """
    mon, yr = _month_year(month, year)
    caller = _caller_id(current_user)
    empty = {
        "month": mon,
        "year": yr,
        # R01: today's own row (or None) so the check-in card shows what the
        # server holds, not what the browser remembers.
        "today": None,
        "days": {},
        "summary": {
            "present": 0,
            "absent": 0,
            "half_day": 0,
            "leave": 0,
            "holiday": 0,
            "week_off": 0,
            "lwp": 0,
            "late": 0,
        },
    }
    if not caller:
        return empty
    db = _get_db()
    if db is None:
        # #1433 review: production with Mongo unreachable -- "unavailable",
        # never an empty month that reads as "you haven't checked in today".
        raise HTTPException(status_code=503, detail=_ATTENDANCE_READ_FAILED)

    try:
        n_days = monthrange(yr, mon)[1]
        start = f"{yr:04d}-{mon:02d}-01"
        end = f"{yr:04d}-{mon:02d}-{n_days:02d}"
        legacy = legacy_day_range(start)
        legacy["$lte"] = legacy_day_range(end)["$lte"]
        coll = db.get_collection("attendance")
        found = list(
            coll.find(
                {
                    "employee_id": caller,
                    "$or": [
                        {"date": {"$gte": start, "$lte": end}},
                        {"date": legacy},
                    ],
                }
            ).limit(400)
        )
        # One row per day; the string-dated (current) row wins over a legacy one.
        by_day: dict = {}
        for r in found:
            d = str(r.get("date", ""))[:10]
            if d and (d not in by_day or isinstance(r.get("date"), str)):
                by_day[d] = r
        records = list(by_day.values())

        # Code map mirrors the HR grid (P/A/HD/L/LWP/WO).
        code_for = {
            "PRESENT": "P",
            "ABSENT": "A",
            "HALF_DAY": "HD",
            "LEAVE": "L",
            "LWP": "LWP",
            "HOLIDAY": "WO",
            "WEEK_OFF": "WO",
        }
        days = {}
        summary = dict(empty["summary"])
        for r in records:
            d = str(r.get("date", ""))[:10]
            status = (r.get("status") or "").upper()
            if d:
                days[d] = code_for.get(status, "-")
            if status == "PRESENT":
                summary["present"] += 1
            elif status == "ABSENT":
                summary["absent"] += 1
            elif status == "HALF_DAY":
                summary["half_day"] += 1
            elif status == "LEAVE":
                summary["leave"] += 1
            elif status == "LWP":
                summary["lwp"] += 1
            elif status in ("HOLIDAY", "WEEK_OFF"):
                summary["week_off"] += 1
            if r.get("is_late"):
                summary["late"] += 1

        today_iso = now_ist().date().isoformat()
        t = coll.find_one({"employee_id": caller, "date": today_iso}) or coll.find_one(
            {"employee_id": caller, "date": legacy_day_range(today_iso)}
        )
        today = t and {
            "attendance_id": t.get("attendance_id"),
            "date": today_iso,
            "status": t.get("status"),
            "check_in": t.get("check_in"),
            "check_out": t.get("check_out"),
            "is_late": bool(t.get("is_late")),
            "store_id": t.get("store_id"),
        }
        return {
            "month": mon,
            "year": yr,
            "today": today,
            "days": days,
            "summary": summary,
        }
    except Exception as e:
        logger.error("Self attendance read failed: %s", e)
        raise HTTPException(status_code=503, detail=_ATTENDANCE_READ_FAILED) from e


# ============================================================================
# OWN LEAVES + BALANCE
# ============================================================================


@router.get("/me/leaves")
async def my_leaves(
    year: Optional[int] = Query(None, ge=2020, le=2100),
    current_user: dict = Depends(get_current_user),
):
    """The requesting employee's OWN leave requests for a calendar year, plus a
    rolled-up balance summary (approved / pending day counts by leave type).

    Fills the gap left by ``/hr/leaves/balance/{employee_id}`` (a stub that
    returns an empty balance). Self-only: filters the ``leaves`` collection to
    the caller's employee_id. A DB outage is a 503, never a 200 with zero
    leaves (STORE-B4-01): the screen must say "could not load", not "none".
    """
    _, yr = _month_year(None, year)
    caller = _caller_id(current_user)
    empty = {
        "year": yr,
        "leaves": [],
        "summary": {"approved_days": 0, "pending_days": 0, "by_type": {}},
    }
    if not caller:
        return empty
    db = _get_db()
    if db is None:
        raise HTTPException(status_code=503, detail=_LEAVES_READ_FAILED)

    try:
        docs = list(
            db.get_collection("leaves").find({"employee_id": caller}).limit(500)
        )

        def _day_count(frm, to):
            try:
                f = datetime.fromisoformat(str(frm)[:10])
                t = datetime.fromisoformat(str(to or frm)[:10])
                d = (t - f).days + 1
                return d if d > 0 else 1
            except Exception:
                return 1

        leaves_out = []
        approved_days = 0
        pending_days = 0
        by_type = {}
        for d in docs:
            frm = d.get("from_date")
            to = d.get("to_date") or frm
            if not frm:
                continue
            # Year filter on the leave start date.
            try:
                if datetime.fromisoformat(str(frm)[:10]).year != yr:
                    continue
            except Exception:
                continue
            status = (d.get("status") or "").upper()
            days = _day_count(frm, to)
            ltype = (d.get("leave_type") or "OTHER").upper()
            if status == "APPROVED":
                approved_days += days
                by_type[ltype] = by_type.get(ltype, 0) + days
            elif status == "PENDING":
                pending_days += days
            leaves_out.append(
                {
                    "leave_id": d.get("leave_id", ""),
                    "leave_type": ltype,
                    "from_date": str(frm)[:10],
                    "to_date": str(to)[:10],
                    "days": days,
                    "status": status,
                    "reason": d.get("reason", ""),
                    "applied_at": _applied_day(d.get("applied_at")),
                }
            )

        leaves_out.sort(key=lambda x: x["from_date"], reverse=True)
        return {
            "year": yr,
            "leaves": leaves_out,
            "summary": {
                "approved_days": approved_days,
                "pending_days": pending_days,
                "by_type": by_type,
            },
        }
    except Exception as e:
        logger.error("Self leaves read failed: %s", e)
        raise HTTPException(status_code=503, detail=_LEAVES_READ_FAILED) from e


@router.post("/me/leaves", status_code=201)
async def apply_my_leave(
    leave: LeaveCreate,
    current_user: dict = Depends(get_current_user),
):
    """Apply for leave as the requesting employee (ANY authenticated role).

    Pure delegation to hr.apply_leave -- the one apply door -- so the
    validation (leave_type whitelist, date order, 1-year backdate cap), the
    overlap-409 rule, the F26 fast-path approval request and the manager bell
    all stay in ONE place. This route exists only because hr_router is mounted
    behind the finance-role gate, which 403s floor staff on POST /hr/leaves.
    Self-pinned: apply_leave takes the employee from current_user, and
    LeaveCreate has no employee_id field, so a caller cannot file for a
    colleague.
    """
    return await _hr_apply_leave(leave, current_user)


@router.post("/me/leaves/{leave_id}/cancel")
async def cancel_my_leave(
    leave_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Cancel the caller's OWN still-PENDING leave request.

    Self-scoped: a leave that does not exist and a leave belonging to a
    colleague return the SAME 404, so ids cannot be probed. Only a PENDING
    leave can be cancelled -- a decided (APPROVED/REJECTED) request is a
    manager's record, not the applicant's to erase. A fast-path (F26) leave's
    open approval request is NOT force-expired here: approve/approve-remote
    re-check status == PENDING before stamping, so actioning a cancelled
    leave's request fails cleanly, and the request TTLs out on its own.

    This is a WRITE, so unlike the /me reads it fails LOUD (503) when the
    leave store is unavailable rather than pretending success.
    """
    caller = _caller_id(current_user)
    repo = get_leave_repository()
    if repo is None:
        raise HTTPException(status_code=503, detail="Leave store unavailable")

    leave = repo.find_by_id(leave_id)
    if not leave or not caller or leave.get("employee_id") != caller:
        raise HTTPException(status_code=404, detail="Leave request not found")
    if leave.get("status") != "PENDING":
        raise HTTPException(
            status_code=400, detail="Only a pending leave request can be cancelled"
        )

    repo.update(
        leave_id,
        {
            "status": "CANCELLED",
            "cancelled_by": caller,
            "cancelled_at": utc_now_iso(),
        },
    )
    return {"message": "Leave request cancelled", "leave_id": leave_id, "status": "CANCELLED"}


# ============================================================================
# OWN LATEST PAYSLIP
# ============================================================================


@router.get("/me/payslip")
async def my_latest_payslip(current_user: dict = Depends(get_current_user)):
    """The requesting employee's OWN most-recent payslip.

    The SAME read as GET /payroll/payslip/{id} (payroll._latest_payslip), so
    the shape and the figures always match the payroll run. Self-only.
    A payslip that cannot be read answers 503: answering "no payslip" told
    staff "No payslip generated yet" while an approved one was on file.

    This is the STAFF door, for every role: a payslip is shown once payroll is
    APPROVED or PAID. While the newest run is a draft the answer carries
    ``not_ready`` (which month) and the newest approved payslip, if any.
    """
    caller = _caller_id(current_user)
    if not caller:
        return {"payslip": None}
    try:
        from .payroll import _latest_payslip

        db = _get_db()
        if db is None:
            # No database handle (a failed connect) is a payslip that cannot
            # be read, not "no payslip": the same 503 as any failed read.
            raise RuntimeError("no database handle")
        return _latest_payslip(db, caller, include_draft=False)
    except Exception as e:
        logger.error("Self payslip read failed: %s", e)
        raise HTTPException(
            status_code=503,
            detail="Your payslip could not be loaded just now. Try again.",
        )


# ============================================================================
# OWN COMMISSION (this month)
# ============================================================================


@router.get("/me/commission")
async def my_commission(
    month: Optional[int] = Query(None, ge=1, le=12),
    year: Optional[int] = Query(None, ge=2020, le=2100),
    current_user: dict = Depends(get_current_user),
):
    """The requesting employee's OWN commission for one month.

    Computed exactly like /payroll/commission/summary but pinned to the caller:
    revenue of orders they sold * their salary_config commission rate. Self-only.
    A missing database or a failed read is a 503, never zeros (which the screen
    shows as "No sales recorded this month yet.").
    """
    mon, yr = _month_year(month, year)
    caller = _caller_id(current_user)
    empty = {
        "month": mon,
        "year": yr,
        "sales_count": 0,
        "revenue": 0.0,
        "commission_rate_percent": 0.0,
        "commission_amount": 0.0,
    }
    if not caller:
        return empty
    db = _get_db()
    if db is None:
        raise HTTPException(status_code=503, detail=_COMMISSION_READ_FAILED)

    try:
        # The IST month as naive-UTC bounds (BUG-104) -- computed "exactly
        # like /payroll/commission/summary", which is the point: the staff
        # member's own view and the manager ledger must see the same month.
        from_dt, to_dt = ist_month_window_utc(yr, mon)
        store_id = current_user.get("active_store_id")

        order_query = {
            "status": {"$in": SALE_DONE_STATUSES},
            "created_at": {"$gte": from_dt, "$lt": to_dt},
            # Superset pre-filter; order_actor_id below decides which field
            # actually credits the sale (same single rule the manager ledger
            # uses, so an employee's own page can never disagree with it).
            "$or": [
                {"salesperson_id": caller},
                {"sales_person_id": caller},
                {"created_by": caller},
            ],
        }
        if store_id:
            order_query["store_id"] = store_id

        orders = list(db.get_collection("orders").find(order_query).limit(20000))
        orders = [o for o in orders if order_actor_id(o) == caller]
        sales_count = len(orders)
        revenue = sum(
            float(o.get("total_amount") or o.get("grand_total") or 0) for o in orders
        )

        rate = 0.0
        cfg = db.get_collection("salary_config").find_one(
            {"employee_id": caller}, {"commission_rate_percent": 1}
        )
        if cfg:
            rate = float(cfg.get("commission_rate_percent") or 0)

        return {
            "month": mon,
            "year": yr,
            "sales_count": sales_count,
            "revenue": round(revenue, 2),
            "commission_rate_percent": rate,
            "commission_amount": round(revenue * rate / 100, 2),
        }
    except Exception as e:
        logger.error("Self commission read failed: %s", e)
        raise HTTPException(status_code=503, detail=_COMMISSION_READ_FAILED) from e
